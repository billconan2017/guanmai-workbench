import asyncio
from datetime import datetime, timedelta
import logging
from types import SimpleNamespace

import httpx

from app.config import Settings
from app.liangmai.client import LiangmaiClient
from app.liangmai.snapshot_circuit import SnapshotCircuit
from app.services import market_feed
from app.services.data_evidence import SH

OPEN = datetime(2026,12,10,13,10,tzinfo=SH)


class Clock:
    def __init__(self):self.at=OPEN.timestamp()
    def __call__(self):return self.at


def client(path,clock,handler):
    settings=Settings(_env_file=None,liangmai_token='isolated-test',liangmai_snapshot_cooldown=60,liangmai_safe_rate=100000,liangmai_peak_rate=100000)
    cli=LiangmaiClient(settings)
    cli.snapshot_circuit=SnapshotCircuit(path,clock=clock)
    # Use the same simulated session for both the breaker and the gateway.
    # Running these 13:10 scenarios at 09:35 used to spend real-clock permits.
    cli._attempt_budget.clock=lambda:datetime.fromtimestamp(clock(),SH)
    cli._http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return cli


def quotes(clock):
    at=datetime.fromtimestamp(clock(),SH).isoformat()
    return [dict(dm=f'{i:06d}',p=10,v=1,pc=1,t=at) for i in range(4600)]


async def test_cooldowns_restarts_aliases_and_single_probe(tmp_path,monkeypatch,caplog):
    clock=Clock()
    # The 15-second retry crosses the primary source's natural-minute boundary.
    clock.at=OPEN.replace(second=50).timestamp()
    calls=[]
    restore=False
    async def upstream(req):
        calls.append((req.url.path.split('/')[-1],clock()))
        await asyncio.sleep(.003)
        return httpx.Response(200,json={'code':0,'data':quotes(clock)}) if restore else httpx.Response(502)
    a,b=[client(tmp_path/'state.json',clock,upstream) for _ in range(2)]
    import app.liangmai.client as module
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=clock))
    caplog.set_level(logging.WARNING)
    try:
        assert (await a.call('market_snapshot_all'))['code']=='502'
        assert a.snapshot_circuit.status()['failures']==1
        assert (await b.call('market_quote_all'))['_meta']['remoteCalls']==0
        assert [api for api,_ in calls]==['market_snapshot_all','market_quote_all']
        for delay in (15,180):
            state=a.snapshot_circuit.status()
            assert state['retry_after_seconds']==delay
            clock.at+=delay-1
            before=len(calls)
            assert (await a.call('market_snapshot_all'))['_meta']['remoteCalls']==0
            assert len(calls)==before
            clock.at+=1
            restore=delay==180
            expected = 1 if restore else 2
            rows=await asyncio.gather(a.call('market_snapshot_all'),b.call('market_quote_all'))
            assert [r['_meta']['remoteCalls'] for r in rows]==[expected,0]
            assert len(calls)==before+expected
            if restore:
                assert rows[0]['ok'] and calls[-1][0]=='market_snapshot_all'
                assert rows[0]['_meta']['freshCodes']==4600
        state=b.snapshot_circuit.status()
        assert state['circuit']=='closed' and state['failures']==0 and state['last_recovery_at']
        assert state['upstream_calls']==len(calls) and state['retry_after_seconds']==60
        assert [e['kind'] for e in state['transitions']][-1]=='recovered'
        assert 'cooldown' in caplog.text and 'recovered' in caplog.text
    finally:
        await a.close()
        await b.close()


async def test_timeout_and_stale_http200_probe(tmp_path,monkeypatch):
    clock=Clock()
    mode=['timeout']
    def send(req):
        if mode[0]=='timeout':raise httpx.ReadTimeout('offline',request=req)
        return httpx.Response(200,json={'code':0,'data':quotes(lambda:clock()-200)})
    cli=client(tmp_path/'state.json',clock,send)
    import app.liangmai.client as module
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=clock))
    try:
        for _ in range(2):
            r=await cli.call('market_snapshot_all')
            assert r['code']=='network_error' and r['_meta']['transport']=='ReadTimeout'
            clock.at+=60
        clock.at+=120
        mode[0]='old'
        r=await cli.call('market_snapshot_all')
        state=cli.snapshot_circuit.status()
        assert not r['ok'] and r['code']=='source_stale'
        assert state['failures']==3 and state['retry_after_seconds']==60 and not state['last_recovery_at']
    finally:
        await cli.close()


async def test_cooldown_reads_stored_source_and_retry_never_sends(tmp_path,monkeypatch):
    clock=Clock()
    c=SnapshotCircuit(tmp_path/'state.json',clock)
    for delay in (15,5):
        token=c.reserve('market_snapshot_all')
        c.started(token,60)
        c.finish(token,True,'502')
        clock.at+=delay
    previous=OPEN-timedelta(minutes=2)
    async def latest(day):
        return dict(payload=quotes(lambda:previous.timestamp()),status='local',fetched_at=previous+timedelta(seconds=5))
    monkeypatch.setattr(market_feed,'latest',latest)
    from app.services import workbench
    monkeypatch.setattr(workbench,'liangmai',SimpleNamespace(snapshot_circuit=c))
    class ClockDate(datetime):
        @classmethod
        def now(cls,tz=None):return datetime.fromtimestamp(clock(),SH)
    monkeypatch.setattr(market_feed,'datetime',ClockDate)
    retained=await market_feed.refresh(str(OPEN.date()))
    assert retained['stale'] and retained['source_at']==previous.isoformat() and retained['rows']==4600
    coverage=dict(status='stale',source_at=previous.isoformat(),as_of=ClockDate.now().isoformat(),fresh_n=0,universe_n=5587)
    state=market_feed.describe_status(coverage,c.status())
    assert (state['phase'],state['source_at'],state['age_seconds'],state['error_code'])==('stale',previous.isoformat(),140,'502')
    assert market_feed.describe_status({**coverage,'status':'closed'},c.status())['phase']=='closed'
    async def read_status():return state
    monkeypatch.setattr(market_feed,'status',read_status)
    assert (await market_feed.retry())['retry_status']=='cooldown'
    assert c.status()['upstream_calls']==2


async def test_half_open_inflight_returns_local_without_waiting_for_collector(tmp_path,monkeypatch):
    clock=Clock()
    c=SnapshotCircuit(tmp_path/'state.json',clock)
    for delay in [60,180]:
        token=c.reserve('market_snapshot_all')
        c.started(token,60)
        c.finish(token,True,'502')
        clock.at+=delay
    assert c.reserve('market_snapshot_all') is not None and c.status()['inflight']
    from app.services import workbench
    monkeypatch.setattr(workbench,'liangmai',SimpleNamespace(snapshot_circuit=c))
    async def local(day):return {'status':'local','stale':True}
    lock=asyncio.Lock()
    monkeypatch.setattr(market_feed,'_lock',lock)
    monkeypatch.setattr(market_feed,'retained',local)
    async with lock:
        result=await asyncio.wait_for(market_feed.refresh(str(OPEN.date())),.15)
    assert result['stale']


async def test_unreadable_circuit_is_visible_and_never_sends(tmp_path):
    p=tmp_path/'bad.json'
    p.write_text('invalid')
    def disabled(_):raise AssertionError('attempted transport')
    c=client(p,Clock(),disabled)
    assert c.snapshot_circuit.status()['error_code']=='circuit_state_unavailable'
    result=await c.call('market_snapshot_all')
    assert result['code']=='circuit_state_unavailable' and result['_meta']['remoteCalls']==0
    await c.close()


async def test_two_old_http200_packets_trip_circuit_even_after_clean_start(tmp_path,monkeypatch):
    clock=Clock()
    clock.at=OPEN.replace(second=50).timestamp()
    cli=client(tmp_path/'state.json',clock,
               lambda req:httpx.Response(200,json={'code':0,'data':quotes(lambda:clock()-180)}))
    import app.liangmai.client as module
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=clock))
    try:
        for delay in (15,0):
            r=await cli.call('market_snapshot_all')
            assert not r['ok'] and r['code']=='source_stale'
            clock.at+=delay
        assert cli.snapshot_circuit.status()['circuit']=='cooldown'
        assert cli.snapshot_circuit.status()['last_source_at'] is None
    finally:
        await cli.close()


async def test_clean_intraday_worker_refuses_a_sparse_success_without_marking_recovery(tmp_path):
    clock=Clock()
    cli=client(tmp_path/'state.json',clock,lambda req:httpx.Response(200,json={
        'code':0,'data':quotes(clock)[:999]}))
    try:
        result=await cli.call('market_snapshot_all',ttl=60)
        assert not result['ok'] and result['code']=='source_insufficient'
        assert cli.snapshot_circuit.status()['failures']==1
        assert cli.snapshot_circuit.status()['last_source_at'] is None
    finally:
        await cli.close()


async def test_reopen_does_not_recover_on_lunch_timestamps_or_handful_of_trades(tmp_path,monkeypatch):
    clock=Clock()
    import app.liangmai.client as module
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=clock))
    clock.at=OPEN.replace(hour=13,minute=0,second=10).timestamp()
    lunch=OPEN.replace(hour=12,minute=59,second=40).timestamp()
    mode=['lunch']
    def upstream(req):
        rows=quotes(lambda:lunch)
        rows+=quotes(clock)[:{'lunch':5,'sparse':1000,'live':4500}[mode[0]]]
        return httpx.Response(200,json={'code':0,'data':rows})
    cli=client(tmp_path/'circuit.json',clock,upstream)
    try:
        for delay in [60,180]:
            result=await cli.call('market_snapshot_all')
            assert not result['ok'] and result['code']=='source_outside_session'
            assert result['_meta']['sampleCodes']==5 and result['_meta']['sampleWatermark'] is None
            assert not cli.snapshot_circuit.status()['last_recovery_at']
            clock.at+=delay
        mode[0]='sparse'
        result=await cli.call('market_snapshot_all')
        assert not result['ok'] and result['code']=='recovery_coverage_insufficient'
        clock.at+=60
        mode[0]='live'
        result=await cli.call('market_snapshot_all')
        assert result['ok'] and result['_meta']['freshCodes']==4500
        assert cli.snapshot_circuit.status()['last_recovery_at']
    finally:
        await cli.close()


def test_standby_funds_cannot_fill_the_recovery_quorum():
    from app.liangmai.snapshot_circuit import market_sample
    clock=Clock()
    stocks=quotes(clock)[:4499]
    funds=[{**stock,'dm':f'51{i:04d}'} for i,stock in enumerate(stocks[:1200])]
    result=market_sample(stocks+funds,datetime.fromtimestamp(clock(),SH))
    assert result.fresh_codes==4499 and result.valid_codes==5699


async def test_closed_tape_recovers_circuit_and_records_the_final_close(tmp_path,monkeypatch):
    """After a genuine intraday failure, the post-close closing tape must let the
    circuit recover instead of probing source_outside_session all night
    (2026-12-11 production incident), and its own close stamp must be recorded so
    the final tape is accepted rather than rejected as a regression."""
    clock=Clock()
    import app.liangmai.client as module
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=clock))
    close=OPEN.replace(hour=15,minute=0,second=3)
    mode=['live']
    def upstream(req):
        if mode[0]=='down':
            # Both primary and standby are down during the genuine outage.
            return httpx.Response(502,json={'code':502,'msg':'bad gateway'})
        # A real post-close packet mixes live-stamped rows with the frozen close.
        at=datetime.fromtimestamp(clock(),SH).isoformat()
        rows=[dict(dm=f'{i:06d}',p=10,v=1,pc=1,t=at) for i in range(4600)]
        if mode[0]=='frozen':
            # The close snapshot dominates the packet, so the 1000th-newest
            # stamp (the watermark) is the frozen close itself.
            rows=[dict(dm=f'{i:06d}',p=10,v=1,pc=1,t=close.isoformat()) for i in range(4600)]
            rows+=[dict(dm=f'{i:06d}',p=10,v=1,pc=1,t=at) for i in range(4600,5100)]
        return httpx.Response(200,json={'code':0,'data':rows})
    cli=client(tmp_path/'circuit.json',clock,upstream)
    try:
        result=await cli.call('market_snapshot_all')
        assert result['ok'] and cli.snapshot_circuit.status()['last_source_at']
        # Two genuine intraday failures trip the circuit.
        mode[0]='down'
        for delay in (60,180):
            clock.at+=delay
            result=await cli.call('market_snapshot_all')
            assert not result['ok']
        assert cli.snapshot_circuit.status()['failures']>=2
        # After the close the provider returns the frozen close tape; wait out
        # the probe backoff so the call actually reaches the wire.
        mode[0]='frozen'
        clock.at=OPEN.replace(hour=22,minute=0).timestamp()
        await asyncio.sleep(0)
        clock.at+=31
        result=await cli.call('market_snapshot_all')
        assert result['ok'] and result['_meta']['sampleWatermark']==close.isoformat()
        status=cli.snapshot_circuit.status()
        assert status['failures']==0 and status['circuit']=='closed'
        assert status['last_recovery_at'] and status['last_source_at'].startswith(close.isoformat())
    finally:
        await cli.close()


async def test_post_close_tape_stamped_past_the_session_is_dated_and_earlier_ones_regress(tmp_path,monkeypatch):
    """Production 2026-12-15: the provider's final tape is stamped 15:35:22, past
    the exchange session, so it never joins the intraday watermark. It must be
    accepted (and dated by its own stamp); a later, weaker 15:30 failover tape
    must be rejected as a regression."""
    clock=Clock()
    import app.liangmai.client as module
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=clock))
    clock.at=OPEN.replace(hour=14,minute=58).timestamp()
    def packet(stamp):
        return [dict(dm=f'{i:06d}',p=10,v=1,pc=1,t=stamp.isoformat()) for i in range(4600)]
    mode=['live']
    def upstream(req):
        if mode[0]=='live':
            return httpx.Response(200,json={'code':0,'data':packet(datetime.fromtimestamp(clock(),SH))})
        if mode[0]=='close':
            return httpx.Response(200,json={'code':0,'data':packet(OPEN.replace(hour=15,minute=35,second=22))})
        return httpx.Response(200,json={'code':0,'data':packet(OPEN.replace(hour=15,minute=30,second=15))})
    cli=client(tmp_path/'circuit.json',clock,upstream)
    try:
        result=await cli.call('market_snapshot_all')
        assert result['ok'] and cli.snapshot_circuit.status()['last_source_at']
        # The whole post-close tape is outside the source session.
        mode[0]='close'
        clock.at=OPEN.replace(hour=17,minute=30,second=32).timestamp()
        result=await cli.call('market_snapshot_all')
        assert result['ok'] and result['_meta']['sampleWatermark'] is None
        assert result['_meta']['sampleOutsideAt']==OPEN.replace(hour=15,minute=35,second=22).isoformat()
        assert cli.snapshot_circuit.status()['last_source_at'].startswith('2026-12-10T15:35:22')
        # An older closing tape from the failover endpoint must not replace it.
        mode[0]='older'
        clock.at=OPEN.replace(hour=20,minute=30,second=36).timestamp()
        result=await cli.call('market_snapshot_all')
        assert not result['ok'] and result['code']=='source_regressed'
    finally:
        await cli.close()


async def test_intraday_frozen_tape_still_trips_the_circuit(tmp_path,monkeypatch):
    """The closed-tape allowance must never weaken intraday freshness rules,
    including after a clean open established a prior source watermark."""
    clock=Clock()
    import app.liangmai.client as module
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=clock))
    mode=['live']
    def upstream(req):
        at=datetime.fromtimestamp(clock(),SH).isoformat() if mode[0]=='live' else OPEN.replace(hour=13,minute=10).isoformat()
        rows=[dict(dm=f'{i:06d}',p=10,v=1,pc=1,t=at) for i in range(4600)]
        return httpx.Response(200,json={'code':0,'data':rows})
    cli=client(tmp_path/'circuit.json',clock,upstream)
    try:
        result=await cli.call('market_snapshot_all')
        assert result['ok'] and cli.snapshot_circuit.status()['last_source_at']
        # The tape freezes while the session is still open: still a failure.
        mode[0]='frozen'
        for delay in (121,180,300):
            clock.at+=delay
            result=await cli.call('market_snapshot_all')
            assert not result['ok'] and result['code']=='source_stale'
        assert cli.snapshot_circuit.status()['failures']>=2
    finally:
        await cli.close()
