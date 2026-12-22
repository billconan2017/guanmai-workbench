from datetime import datetime, timedelta
import httpx

from app.config import Settings
from app.liangmai.attempt_budget import AttemptBudget, SH
from app.liangmai.client import LiangmaiClient
from app.liangmai.snapshot_circuit import SnapshotCircuit


async def test_opening_counts_transport_across_clients_and_keeps_snapshot_capacity(tmp_path):
    start = datetime(2026, 12, 10, 9, 30, tzinfo=SH)
    now = start - timedelta(seconds=1)
    path = tmp_path / "budget.sqlite3"
    requests = []
    def transport(r):
        requests.append(r.url.path)
        rows=([dict(dm=f'{i:06d}',p=10,v=2,pc=1,t=now.isoformat()) for i in range(1000)]
              if r.url.path.endswith('/market_snapshot_all') else [{"ok":True}])
        return httpx.Response(200, json={"code":0, "data":rows})
    async def available_slot(api):
        return None
    clients = []
    for _ in range(2):
        cli = LiangmaiClient(Settings(_env_file=None, liangmai_token="test",liangmai_snapshot_cooldown=60))
        cli._http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        cli._slot = available_slot
        cli._attempt_budget = AttemptBudget(path, lambda:now)
        cli.snapshot_circuit = SnapshotCircuit(tmp_path/'opening-circuit.json', lambda:now.timestamp())
        clients.append(cli)
    assert not clients[0]._attempt_budget.opening("2026-12-10")["complete"]
    for i in range(30):
        now = start + timedelta(minutes=i)
        cli = clients[i%2]
        snapshot = await cli.call("market_snapshot_all")
        assert snapshot["ok"]
        for _ in range(3):
            reply = await cli.chart_request("kline_vip_history", {"full_code":"600198","interval":"1","lt":5}, timeout=1,
                                            on_attempt=None, priority="calibration")
            assert reply["ok"] and reply["_meta"]["remoteCalls"]==1
    now += timedelta(minutes=1)
    audit = AttemptBudget(path, lambda:now).opening("2026-12-10")
    assert audit["complete"] and audit["observed_attempts"]==len(requests)==sum(c.get_status()["remoteCalls"] for c in clients)==120
    assert audit["minute_limit"]==180 and audit["limit"]==30*180
    assert sum("market_snapshot_all" in r for r in requests)==30
    assert (await clients[0].call("basic_stock_list"))["ok"]
    for cli in clients:
        await cli.close()


def test_calibration_limit_and_no_claim_about_unobserved_open(tmp_path):
    now = datetime(2026, 12, 10, 10, 5, tzinfo=SH)
    meter = AttemptBudget(tmp_path/"meter.db", lambda:now)
    for _ in range(60):
        assert meter.start("kline_latest","calibration") is None
    assert meter.start("kline_history","calibration")[0]=="calibration_minute"
    assert meter.start("market_snapshot_all","standard") is None
    assert not meter.opening(now.date().isoformat())["complete"]
    now += timedelta(minutes=1)
    assert meter.start("kline_latest","calibration") is None


def test_background_cannot_use_opening_quotes_and_releases_at_ten(tmp_path):
    from app.liangmai.bucket import history_lane
    now=datetime(2026,12,11,9,59,58,tzinfo=SH)
    meter=AttemptBudget(tmp_path/'reserve.sqlite',lambda:now)
    marker=history_lane.set('daily')
    try:
        assert meter.start('kline_vip_history','standard')==('opening_realtime',2)
        assert meter.history_pause()==2
        now+=timedelta(seconds=2)
        assert meter.start('kline_vip_history','standard') is None
    finally:
        history_lane.reset(marker)
    assert meter.opening('2026-12-11')['observed_attempts']==0


async def test_meter_short_lock_yields_and_counts_exactly_one(tmp_path):
    import asyncio
    import sqlite3
    path=tmp_path/'contended.sqlite'
    now=datetime(2026,12,11,9,31,tzinfo=SH)
    meter=AttemptBudget(path,lambda:now)
    with meter.database():
        pass
    with sqlite3.connect(path) as lock:
        lock.execute('BEGIN IMMEDIATE')
        task=asyncio.create_task(meter.transport_start('market_quote_multi','standard'))
        await asyncio.sleep(.025)
        assert not task.done()
        lock.commit()
        assert await task is None
    assert meter.opening('2026-12-11')['observed_attempts']==1

def test_primary_once_per_session_minute_allows_standby(tmp_path):
    now=datetime(2026,12,11,9,30,tzinfo=SH)
    a,b=[AttemptBudget(tmp_path/'meter',lambda:now) for _ in range(2)]
    for h,m in [(9,30),(10,0),(11,29),(13,0),(14,59)]:
        now=now.replace(hour=h,minute=m,second=1)
        assert a.start('market_snapshot_all','standard') is None
        now=now.replace(second=59)
        assert b.start('market_snapshot_all','standard')==('opening_snapshot_minute',1)
        assert b.start('market_quote_all','standard') is None
        assert a.start('market_quote_all','standard') is None
        assert a.capacity(now)['total_used']==3


async def test_capacity_one_bucket_paces_background_at_safe_rate_and_live_at_peak(monkeypatch):
    from app.liangmai.attempt_budget import intraday_panel,watched_chart
    for peak,safe in [(180,120),(90,90),(1000,120)]:
        cli=LiangmaiClient(Settings(_env_file=None,liangmai_token='test',liangmai_peak_rate=peak))
        cli._attempt_budget.clock=lambda:datetime(2026,12,11,10,0,tzinfo=SH)
        now=[0.]
        cli._bucket.clock=lambda:now[0]
        times=[]
        def send(req):
            times.append(now[0])
            return httpx.Response(200,json={'code':0,'data':[1]})
        async def sleep(seconds):
            now[0]+=seconds
        monkeypatch.setattr('app.liangmai.client.asyncio.sleep',sleep)
        cli._http=httpx.AsyncClient(transport=httpx.MockTransport(send))
        try:
            assert (await cli._send('basic_trade_calendar',{}))['ok']
            for context,api in [(watched_chart,'kline_vip_history'),(intraday_panel,'flow_sector_map')]:
                token=context.set(True)
                try:
                    assert (await cli._send(api,{}))['ok']
                finally:
                    context.reset(token)
            assert (await cli._send('kline_vip_history',{},priority='calibration'))['ok']
            assert (await cli._send('market_snapshot_all',{}))['ok']
            status=cli.get_status()
            assert status['globalPeakPerMinute']==min(peak,180) and status['safeRatePerMinute']==safe
            assert times[0]==0 and times[1]==60/safe
            assert all(abs(b-a-60/min(180,peak))<1e-8 for a,b in zip(times[1:],times[2:]))
        finally:
            await cli.close()
