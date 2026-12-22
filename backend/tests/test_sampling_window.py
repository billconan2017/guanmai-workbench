"""Transport-only tests. Every URL uses a MockTransport, every lease a temporary directory."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import Settings
from app.liangmai import client as gateway
from app.liangmai.sampling_window import SamplingWindow, sampling_window
from app.liangmai.snapshot_circuit import SnapshotCircuit
from app.services import market_feed as feed, workbench as wb
from app.services.data_evidence import SH

PRIMARY = 'market_snapshot_all'
BACKUP = 'market_quote_all'
DAY = '2026-12-11'


def at(hms):
    return datetime.fromisoformat(DAY + 'T' + hms).replace(tzinfo=SH)


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    class Clock(datetime):
        when = at('10:07:20')

        @classmethod
        def now(cls, tz=None):
            return cls.when.astimezone(tz)

    for module in (feed, gateway, wb):
        monkeypatch.setattr(module, 'datetime', Clock)
    cli = gateway.LiangmaiClient(Settings(
        _env_file=None, liangmai_token='isolated-test', liangmai_snapshot_cooldown=15,
        liangmai_gateway='https://invalid.example.test/api/gateway'))
    cli.snapshot_circuit = SnapshotCircuit(tmp_path/'circuit.json', clock=lambda: Clock.when.timestamp())
    cli._attempt_budget.clock = lambda: Clock.when
    cli._slot = AsyncMock(return_value=None)
    r = SimpleNamespace(cli=cli, clock=Clock, sent=[], handler=None, budgets=[])

    async def send(req):
        name = req.url.path.split('/')[-1]
        r.sent.append(name)
        timer = cli._round_timer.get()
        r.budgets.append(timer.when() - asyncio.get_running_loop().time())
        return await r.handler(name)

    cli._http = httpx.AsyncClient(transport=httpx.MockTransport(send))
    monkeypatch.setattr(wb, 'liangmai', cli)
    monkeypatch.setattr(feed, '_lock', asyncio.Lock())
    monkeypatch.setattr(feed, '_last', None)
    monkeypatch.setattr(feed, '_next', 0.)
    monkeypatch.setattr(wb, 'save_evidence', AsyncMock(return_value={'status':'error'}))
    monkeypatch.setattr(feed, 'retained', AsyncMock(return_value={'stale':True}))
    monkeypatch.setattr(feed.market_minute_store, 'submit_upstream_gap', lambda *a, **k: None)
    try:
        yield r
    finally:
        await cli.close()


@pytest.mark.parametrize(('start','budget'),[
    ('09:30:20',58),('09:43:50',58),('09:59:20',58),('10:00:00',77),
    ('11:29:54',36),('13:00:20',77),('14:59:59',31)])
async def test_budget_propagates_through_live_refresh(rig, start, budget):
    rig.clock.when = at(start)
    window = sampling_window(at(start))
    assert (window.finish_by - at(start)).total_seconds() == budget
    rig.handler = AsyncMock(return_value=httpx.Response(403))
    await feed.refresh(DAY, scheduled=True)
    assert rig.sent == [PRIMARY]
    assert budget - 2 < rig.budgets[0] <= budget
    assert rig.cli.last_snapshot_round['transports'] == 1
    assert wb.save_evidence.await_args.args[-1]['code'] == '403'


@pytest.mark.parametrize('start',['09:29:59','11:30:00','12:59:59','15:00:00','18:00:00'])
async def test_delayed_live_only_job_never_starts_in_recess(rig, start):
    rig.clock.when = at(start)
    assert sampling_window(rig.clock.when) is None
    assert sampling_window(at('10:07:20')+timedelta(days=1)) is None
    assert await feed.refresh(DAY, scheduled=True) is None
    assert (await feed.refresh(DAY, live_only=True))['stale']
    assert not rig.sent
    wb.save_evidence.assert_not_awaited()


@pytest.mark.parametrize(('start','end'),[('11:29:40','11:30:00'),('14:59:40','15:00:00')])
@pytest.mark.parametrize('phase',['response','queued','meter'])
async def test_no_new_standby_during_break_after_primary_or_permit_wait(rig, start, end, phase):
    rig.clock.when = at(start)

    async def finish_primary(name):
        assert name == PRIMARY
        if phase == 'response':
            rig.clock.when = at(end)
        return httpx.Response(502)

    async def slot(name):
        if name == BACKUP and phase == 'queued':
            rig.clock.when = at(end)

    async def meter(name, priority, **kwargs):
        if name == BACKUP and phase == 'meter':
            rig.clock.when = at(end)

    rig.handler = finish_primary
    rig.cli._slot = slot
    rig.cli._attempt_budget.transport_start = meter
    r = await rig.cli.call(PRIMARY, deadline=sampling_window(at(start)))
    assert (r['code'],r['_meta']['remoteCalls']) == ('502',1)
    assert rig.sent == [PRIMARY]
    assert r['_meta']['standbySkipped']
    assert rig.cli.snapshot_circuit.status()['failures'] == 1
    assert rig.cli.last_snapshot_round['standby_at'] is None


async def test_too_little_room_for_standby_keeps_original_failure(rig):
    start = rig.clock.when = at('09:31:20')

    async def upstream(name):
        rig.clock.when = start + timedelta(seconds=43)
        return httpx.Response(503)

    rig.handler = upstream
    r = await rig.cli.call(PRIMARY, deadline=sampling_window(start))
    assert r['code'] == '503' and rig.sent == [PRIMARY]
    assert r['_meta']['standbySkipped'] == 'standby_window'


async def test_standby_queue_timeout_preserves_original_failure(rig):
    rig.handler = AsyncMock(return_value=httpx.Response(502))

    async def slot(name):
        if name == BACKUP:
            await asyncio.Event().wait()

    rig.cli._slot = slot
    cutoff = rig.clock.when + timedelta(seconds=15.05)
    window = SamplingWindow(cutoff,cutoff)
    r = await asyncio.wait_for(rig.cli.call(PRIMARY,deadline=window),2)
    assert (r['code'],r['_meta']['remoteCalls'],r['_meta']['standbySkipped']) == ('502',1,'standby_window')
    assert rig.sent == [PRIMARY]
    assert rig.cli.snapshot_circuit.status()['error_code'] == '502'


async def test_transport_started_before_cutoff_can_return_after_recess(rig):
    rig.clock.when = at('11:29:50')

    async def upstream(name):
        rig.clock.when = at('11:29:58' if name==PRIMARY else '11:30:05')
        return httpx.Response(502 if name==PRIMARY else 503)

    rig.handler = upstream
    r = await rig.cli.call(PRIMARY,deadline=sampling_window(rig.clock.when))
    assert rig.sent == [PRIMARY,BACKUP]
    assert r['code']=='503' and r['_meta']['primaryError']=='502'
    assert rig.cli.last_snapshot_round['transports']==2
    assert datetime.fromisoformat(r['_meta']['roundStartedAt']) == at('11:29:50')
    assert datetime.fromisoformat(r['_meta']['providerAttemptedAt']) == at('11:29:58')
    assert datetime.fromisoformat(rig.cli.last_snapshot_round['finished_at']) == at('11:30:05')
    assert rig.cli.snapshot_circuit.status()['failures']==1


@pytest.mark.parametrize('code',[429,502,503])
async def test_retry_after_is_binding_on_both_sources(rig,code):
    rig.handler = AsyncMock(return_value=httpx.Response(code,headers={'Retry-After':'123'}))
    window = sampling_window(rig.clock.when)
    r = await rig.cli.call(PRIMARY,deadline=window)
    assert str(r['code']) == str(code)
    assert r['_meta']['retryAfterSeconds'] == 123
    assert rig.cli.snapshot_circuit.status()['retry_after_seconds'] == 123
    retry = await rig.cli.call(BACKUP,deadline=window)
    assert retry['_meta']['remoteCalls'] == 0
    assert rig.sent == [PRIMARY]


def previous_error(rig):
    c=rig.cli.snapshot_circuit
    lease=c.reserve(PRIMARY)
    c.started(lease,15)
    c.finish(lease,True,'502')
    rig.clock.when+=timedelta(seconds=16)
    return c


def expire_round(cli):
    # Expire the real asyncio timer in the transport owner's task, rather than
    # manufacturing TimeoutError or sleeping through a 77-second session.
    cli._round_timer.get().reschedule(asyncio.get_running_loop().time())


@pytest.mark.parametrize('phase',['queue','primary','standby'])
async def test_actual_round_deadline_counts_only_wire_failures(rig,phase):
    c = previous_error(rig)

    async def slot(name):
        if phase=='queue':
            expire_round(rig.cli)
            await asyncio.Event().wait()

    async def upstream(name):
        if name==PRIMARY and phase=='standby':
            return httpx.Response(502)
        expire_round(rig.cli)
        await asyncio.Event().wait()

    rig.cli._slot = slot
    rig.handler = upstream
    result = await asyncio.wait_for(rig.cli.call(PRIMARY,deadline=sampling_window(rig.clock.when)),2)
    state = c.status()
    assert result['code'] == 'deadline_exceeded'
    assert not state['inflight'] and not rig.cli._inflight
    expected = {'queue':0,'primary':1,'standby':2}[phase]
    assert result['_meta']['remoteCalls']==len(rig.sent)==expected
    if phase=='standby':
        assert result['_meta']['primaryError']=='502'
        assert rig.cli.last_snapshot_round['standby_at'] is not None
    assert state['upstream_calls']==1+expected
    if phase=='queue':
        assert state['failures']==1 and state['error_code']=='502'
        assert rig.cli.last_snapshot_round is None
    else:
        assert state['failures']==2 and state['retry_after_seconds']==180
        assert state['error_code']=='deadline_exceeded'


async def test_queue_expiry_does_not_persist_synthetic_receipt(rig):
    async def slot(name):
        expire_round(rig.cli)
        await asyncio.Event().wait()

    rig.cli._slot = slot
    result=await asyncio.wait_for(feed.refresh(DAY,scheduled=True),2)
    assert result['stale'] and not rig.sent
    wb.save_evidence.assert_not_awaited()
    assert rig.cli.snapshot_circuit.status()['failures']==0


@pytest.mark.parametrize('phase',['primary','standby'])
async def test_owner_shutdown_releases_lease_preserving_prior_streak(rig,phase):
    c = previous_error(rig)
    started=asyncio.Event()

    async def upstream(name):
        if phase=='standby' and name==PRIMARY:
            return httpx.Response(502)
        started.set()
        await asyncio.Event().wait()

    rig.handler=upstream
    task=asyncio.create_task(rig.cli.call(PRIMARY,deadline=sampling_window(rig.clock.when)))
    await asyncio.wait_for(started.wait(),2)
    await rig.cli.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    status=c.status()
    assert not status['inflight'] and not rig.cli._inflight
    assert status['upstream_calls']==1+len(rig.sent)
    assert (status['failures'],status['error_code']) == (1,'502')
    assert rig.cli.last_snapshot_round is None


async def test_cancelled_follower_cannot_abort_shared_poll(rig):
    started=asyncio.Event()
    release=asyncio.Event()

    async def upstream(name):
        started.set()
        await release.wait()
        return httpx.Response(403)

    rig.handler=upstream
    owner=asyncio.create_task(rig.cli.call(PRIMARY,deadline=sampling_window(rig.clock.when)))
    await asyncio.wait_for(started.wait(),2)
    window=sampling_window(rig.clock.when+timedelta(microseconds=1))
    peer=asyncio.create_task(rig.cli.call(PRIMARY,deadline=window))
    await asyncio.sleep(0)
    peer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await peer
    assert rig.cli.snapshot_circuit.status()['inflight']
    assert rig.cli.snapshot_circuit.status()['failures']==0
    release.set()
    assert (await owner)['code']=='403' and rig.sent==[PRIMARY]
    assert rig.cli.get_status()['coalesced']==1


@pytest.mark.parametrize(('stage','live_only'),[('live',True),('review',False),('quote',True)])
async def test_collect_propagates_live_only_without_disabling_close_archive(rig,monkeypatch,stage,live_only):
    from app.services import auction_evidence

    execute=AsyncMock()

    @asynccontextmanager
    async def begin():
        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(wb,'engine',SimpleNamespace(begin=begin))
    monkeypatch.setattr(wb,'COLLECT_LOCK',asyncio.Lock())
    monkeypatch.setattr(wb,'save_evidence',AsyncMock(return_value={'status':'ready'}))
    monkeypatch.setattr(wb,'update_job',AsyncMock())
    monkeypatch.setattr(auction_evidence,'collect',AsyncMock(return_value={'ok':True}))
    monkeypatch.setattr(feed,'refresh',AsyncMock(return_value={'status':'local'}))
    monkeypatch.setattr(rig.cli,'call',AsyncMock(return_value={'ok':True}))
    await wb.collect('isolated-job',DAY,stage,[])
    feed.refresh.assert_awaited_once_with(DAY,live_only=live_only)
    assert wb.update_job.await_args.args[-1] is True
    assert execute.await_count==1


async def test_queued_opening_slot_never_spends_the_next_primary(rig):
    rig.clock.when=at('09:30:20')
    async def slot(name):
        rig.clock.when=at('09:31:01')
    rig.cli._slot=slot
    rig.cli._attempt_budget.transport_start=AsyncMock(return_value=None)
    await feed.refresh(DAY,scheduled=True)
    rig.cli._attempt_budget.transport_start.assert_not_awaited()
    wb.save_evidence.assert_not_awaited()
    assert not rig.sent and not rig.cli.snapshot_circuit.status()['failures']


@pytest.mark.parametrize('api',[PRIMARY,BACKUP])
async def test_manual_directory_refresh_reuses_local_receipt(rig,monkeypatch,api):
    from app.services import data_browser as browser
    rig.clock.when=at('09:33:13')
    monkeypatch.setattr(browser,'datetime',rig.clock)
    monkeypatch.setattr(browser,'store',lambda *args:None)
    monkeypatch.setattr(browser,'receipt_display',AsyncMock(return_value={
        'receipt_origin':'audit','status':'ready','rows':[{'item':'stored'}]}))
    call=AsyncMock()
    monkeypatch.setattr(browser.liangmai,'call',call)
    row=await browser.query(api,{},True)
    call.assert_not_awaited()
    assert row['rows']==[{'item':'stored'}] and '本地收件' in row['message']


def test_transport_log_contains_timestamps_not_vendor_messages(tmp_path,monkeypatch):
    import json
    monkeypatch.setenv('GUANMAI_HEALTH_ROOT',str(tmp_path))
    start=at('09:30:20').isoformat()
    feed._trace(DAY,dict(api=PRIMARY,started_at=start,standby_at=at('09:30:52').isoformat(),
                         payload='not stored',primary_error='502',error='fakeVendorMessage'),31)
    path=tmp_path/'sampling'/(DAY+'.jsonl')
    row=json.loads(path.read_text())
    assert row['primary_error']=='502' and row['error']=='other' and 'payload' not in row
    assert row['started_at']==start and row['receipt_id']==31 and path.stat().st_mode&0o777==0o600
