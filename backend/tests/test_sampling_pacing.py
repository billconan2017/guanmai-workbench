"""Test the same shared budget used in production with deterministic clocks."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx

from app.config import Settings
from app.liangmai.attempt_budget import AttemptBudget, SH
from app.liangmai.bucket import TokenBucket
from app.liangmai.client import LiangmaiClient
from app.liangmai.snapshot_circuit import SnapshotCircuit
from app.services import market_feed as feed


OPEN = datetime(2026, 12, 14, 9, 30, tzinfo=SH)
PRIMARY = 'market_snapshot_all'
BACKUP = 'market_quote_all'


def test_reserve_each_opening_minute_under_duplicate_and_standby_pressure(tmp_path):
    now = OPEN - timedelta(seconds=1)
    a, b = [AttemptBudget(tmp_path/'budget', lambda: now) for _ in range(2)]
    with a.database():
        pass
    for minute in range(30):
        now = OPEN + timedelta(minutes=minute)
        # A slow standby can cross a minute boundary.
        if minute:
            b.start(BACKUP, 'standard')
        for _ in range(3):
            a.start('kline_vip_history', 'calibration')
        now += timedelta(seconds=20)
        assert b.start(PRIMARY, 'standard') is None
        now += timedelta(seconds=15)
        assert a.start(PRIMARY, 'standard')
        a.start(BACKUP, 'standard')
    now = OPEN + timedelta(minutes=30)
    receipt = a.opening('2026-12-14')
    assert receipt['observed_attempts'] == 30*(3+1+1)+29 and receipt['complete']
    assert receipt['limit'] == 5400 and receipt['minute_limit']==180
    assert [r['minute'] for r in receipt['by_minute'] if r['api']==PRIMARY] == [f'09:{i:02}' for i in range(30,60)]
    assert a.start(PRIMARY, 'standard') is None


def test_no_opening_request_on_recess_boundary():
    assert feed._opening_delay(OPEN) == 20
    assert feed._opening_delay(OPEN.replace(hour=13,minute=0,second=4)) == 16
    assert feed._opening_delay(OPEN.replace(second=22)) == 0
    assert feed._next_opening_slot(OPEN.replace(second=32)) == OPEN.replace(minute=31,second=20)
    assert feed._next_opening_slot(OPEN.replace(hour=10)) is None


async def test_recovery_is_one_transport_then_backoff(tmp_path):
    now = OPEN.replace(hour=13,minute=30,second=50).timestamp()
    calls = []
    def send(req):
        calls.append(req.url.path)
        return httpx.Response(502)
    cli = LiangmaiClient(Settings(_env_file=None,liangmai_token='test'))
    cli.snapshot_circuit = SnapshotCircuit(tmp_path/'circuit', clock=lambda: now)
    cli._http = httpx.AsyncClient(transport=httpx.MockTransport(send))
    async def slot(api):
        return None
    cli._slot = slot
    cli._attempt_budget.clock = lambda: datetime.fromtimestamp(now, SH)
    try:
        for index, wait in enumerate((15,180,60,60,90,120,120)):
            start = len(calls)
            response = await cli.call(PRIMARY)
            assert response['_meta']['remoteCalls'] == (2 if index<2 else 1)
            assert cli.snapshot_circuit.status()['retry_after_seconds'] == wait
            now += wait-.01
            assert (await cli.call(PRIMARY))['_meta']['remoteCalls'] == 0
            assert len(calls)-start == response['_meta']['remoteCalls']
            now += .01
    finally:
        await cli.close()


async def test_primary_and_retry_after_are_shared_before_wire_send(tmp_path):
    now = OPEN
    sent = []
    def respond(req):
        sent.append(req.url.path.split('/')[-1])
        if sent[-1]=='market_quote_multi':
            return httpx.Response(429,headers={'Retry-After':'45'})
        return httpx.Response(200,json={'code':0,'data':[1]})
    clients = [LiangmaiClient(Settings(_env_file=None,liangmai_token='test')) for _ in range(2)]
    for cli in clients:
        cli._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        cli._bucket = TokenBucket(tmp_path/'shared',lambda:now.timestamp())
        cli._attempt_budget = AttemptBudget(tmp_path/'shared',lambda:now)
    a,b = clients
    try:
        for h,m in [(9,30),(10,0),(13,0)]:
            now = OPEN.replace(hour=h,minute=m)
            assert (await a._send(PRIMARY,{}))['ok']
            now += timedelta(seconds=20)
            duplicate = await b._send(PRIMARY,{})
            assert duplicate['_meta']['budgetScope']=='opening_snapshot_minute'
            assert duplicate['_meta']['remoteCalls']==0
            now += timedelta(seconds=1)
            assert (await b._send(BACKUP,{}))['ok']
            assert a._attempt_budget.capacity(now)['total_used']==2
        assert sent==[PRIMARY,BACKUP]*3
        now += timedelta(seconds=1)
        limited=await a._send('market_quote_multi',{})
        assert limited['_meta']['remoteCalls']==1
        now += timedelta(seconds=5)
        denied=await b._send(BACKUP,{})
        assert denied['_meta']['remoteCalls']==0 and denied['_meta']['retryAfterSeconds']==40
        assert sent==[PRIMARY,BACKUP]*3+['market_quote_multi']
        assert a._attempt_budget.capacity(now)['total_used']==3
    finally:
        for cli in clients:
            await cli.close()


async def test_opening_clock_and_slow_catchup_independent_of_watchdog(monkeypatch):
    from app.services import workbench
    now = OPEN
    hits = []
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return now
    async def pause(n):
        nonlocal now
        now += timedelta(seconds=n)
    async def refresh(day,scheduled=False):
        assert scheduled
        hits.append(now)
        if len(hits)==2:
            return None
        feed._next = now.timestamp()+60
        await pause(38)
        return {'status':'ready'}
    async def calendar():
        return ['2026-12-14']
    monkeypatch.setattr(feed, 'datetime', Clock)
    monkeypatch.setattr(feed, 'time', SimpleNamespace(monotonic=lambda:now.timestamp()))
    monkeypatch.setattr(feed, 'asyncio', SimpleNamespace(sleep=pause))
    monkeypatch.setattr(feed, 'stored_calendar', calendar)
    monkeypatch.setattr(feed, 'refresh', refresh)
    monkeypatch.setattr(feed, '_next', 0)
    monkeypatch.setattr(workbench.liangmai, 'snapshot_eligible_at', lambda api:0)
    await feed._scheduled('2026-12-14', continuous=True)
    assert hits == [OPEN.replace(second=20), OPEN.replace(minute=31,second=20)]


async def test_auction_deadline_not_cleared_by_an_unrelated_request(monkeypatch):
    cli = LiangmaiClient(Settings(_env_file=None,liangmai_token='test'))
    arrived, release = asyncio.Event(), asyncio.Event()
    async def inner(api,*args):
        if api=='auction':
            arrived.set()
            await release.wait()
        return cli._deadline_stop()
    monkeypatch.setattr(cli, '_call_inner', inner)
    task = asyncio.create_task(cli.call('auction',deadline=lambda:datetime.now(SH)-timedelta(seconds=3)))
    await arrived.wait()
    assert not await cli.call('normal')
    release.set()
    assert await task
    assert not cli._deadline_stop()
