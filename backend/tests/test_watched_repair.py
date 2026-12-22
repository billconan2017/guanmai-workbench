"""Local fixtures only: a dead snapshot must never block an active stock."""
from datetime import datetime, timedelta
import asyncio

import pytest

from app.chart_feed import watch_minutes as wm
from app.chart_feed.collector import Collector, Control
from app.chart_feed.store import ParquetStore
from app.liangmai.attempt_budget import watched_chart
from app.liangmai.bucket import foreground_chart
from app.services.data_evidence import SH

CODE='000530'
DAY='2026-12-14'


def at(hm):
    return datetime.fromisoformat(DAY+'T'+hm).replace(tzinfo=SH)


def candle(t):
    return dict(t=t.isoformat(), source_at=t.isoformat(), observed_at=t.isoformat(),
                source=wm.API, quality='calibrated', o=11, h=12, l=10, c=11, v=10, amount=11000)


@pytest.fixture
def replay(tmp_path,monkeypatch):
    clock=[at('09:48:10')]
    history=[]
    calls=[]
    async def calibrated(codes, day, now):
        assert codes==[CODE] and day==DAY
        return {CODE:history}

    async def wire(api, params, on_attempt, timeout):
        assert api=='kline_vip_history' and params['cq']=='n' and params['interval']=='1'
        assert params['full_code']=='000530.SZ' and 1<=params['lt']<=60
        assert on_attempt is None and timeout==10
        t=datetime.strptime(params['st'],'%Y%m%d%H%M%S').replace(tzinfo=SH)
        assert not (t.hour<12 and int(params['et'][8:10])>=13)
        items=[]
        for _ in range(params['lt']):
            t+=timedelta(minutes=1)
            items.append(dict(code=CODE,t=t.isoformat(),o=11,h=12,l=10,c=11,a=11000,v=10))
        assert t.strftime('%Y%m%d%H%M%S')==params['et']
        calls.append((params['st'][8:],params['et'][8:],watched_chart.get(),foreground_chart.get()))
        return dict(ok=True,data=items)
    monkeypatch.setattr(wm.quote_calibrate,'read_minutes',calibrated)
    monkeypatch.setattr(wm.liangmai,'chart_request',wire)
    return ParquetStore(tmp_path),clock,history,calls


async def test_watch_tail_during_outage_skip_calibrations_and_resume(replay):
    store,clock,history,calls=replay
    history.extend([candle(at(t)) for t in ('09:31','09:32')])
    history.append(dict(candle(at('09:33')),quality='repeat'))
    worker=Collector(store=store,clock=lambda:clock[0])
    worker.control.register(CODE,DAY,clock[0].timestamp())
    try:
        values=await asyncio.gather(*[worker.collect_now(CODE,DAY)for _ in range(10)])
        assert calls==[('093200','094800',True,True)]
        assert all(v['status']=='fresh' and v['rows']==18 for v in values)
        assert len(store.read_frequency(CODE,DAY,'1m'))==16
        assert not foreground_chart.get() and not watched_chart.get()
        r=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
        assert not r['missing_native'] and not r['changed'] and len(calls)==1
    finally:
        await worker.stop()


async def test_delayed_tail_cannot_starve_earlier_window(replay,monkeypatch):
    store,clock,history,calls=replay
    history.append(candle(at('09:46')))
    wire=wm.liangmai.chart_request
    async def lag(*a,**kw):
        reply=await wire(*a,**kw)
        reply['data'].pop()
        return reply
    with monkeypatch.context() as m:
        m.setattr(wm.liangmai,'chart_request',lag)
        first=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
    assert first['last_failed']==at('09:48').isoformat()
    clock[0]+=timedelta(minutes=1)
    second=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True,last_failed=first['last_failed'])
    assert calls[-1]==('093000','094500',False,False) and not second['last_failed']
    third=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True,last_failed=second['last_failed'])
    assert calls[-1]==('094700','094900',True,True) and not third['missing_native']


async def test_long_outage_prioritizes_tail_and_fills_holes_across_lunch(replay):
    store,clock,history,calls=replay
    clock[0]=at('13:11:10')
    r=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
    assert calls==[('130000','131100',True,True)] and r['missing_native']==120
    r=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
    assert calls==[('130000','131100',True,True),('093000','103000',False,False)]
    assert r['changed']==60 and r['missing_native']==60
    # A later worker may finish the missing hour, not chase a closed chart.
    clock[0]=at('14:12:12')
    r=await wm.repair(ParquetStore(store.root),CODE,DAY,lambda:clock[0],active=False,
                      until=datetime.fromisoformat(r['repair_until']))
    assert calls[-1]==('103000','113000',False,False)
    assert r['missing_native']==0 and r['observed']==131
    assert store.read_frequency(CODE,DAY,'1m')[-1]['time']==DAY+' 13:11:00'


async def test_deferred_is_local_and_durable_after_lease(replay,monkeypatch):
    store,clock,history,calls=replay
    worker=Collector(store=store,clock=lambda:clock[0])
    async def wait(*a,**kw):
        return dict(ok=False,code=429,_meta=dict(remoteCalls=0,budgetScope='opening_30m',retryAfterSeconds=50))
    try:
        worker.control.register(CODE,DAY,clock[0].timestamp())
        with monkeypatch.context() as m:
            m.setattr(wm.liangmai,'chart_request',wait)
            v=await worker.collect_now(CODE,DAY)
        assert v['deferred'] and not v['failures'] and v['status']=='pending'
        assert v['missing_native']==18 and v['first_gap'].startswith(DAY+'T09:31')
        clock[0]=at('10:01:20')
        assert Control(store.root).work(clock[0],[],True)==[(CODE,DAY)]
        v=await worker.collect_now(CODE,DAY)
        assert not v['repair_until'] and calls==[('093000','094800',False,False)]
        assert not Control(store.root).work(at('10:08'),[],True)
    finally:
        await worker.stop()


async def test_rejected_market_data_never_fills_missing_slots(replay):
    store,clock,history,calls=replay
    good=dict(code=CODE,t=at('09:31').isoformat(),o=11,h=12,l=10,c=11,a=11000,v=10)
    bad=[dict(good,code='600000'),dict(good,cq='f'),dict(good,t='2026-12-11 09:31:00'),
         dict(good,t=at('09:40').isoformat()),dict(good,c=15),dict(good,interval=5)]
    slots=[at('09:31')]
    assert not wm.decode(CODE,DAY,slots,dict(data=bad),clock[0]).rows
    assert not wm.decode(CODE,DAY,slots,dict(data=[good,dict(good,c=10)]),clock[0]).rows
    with pytest.raises(ValueError):
        await wm.repair(store,CODE,'2026-12-11',lambda:clock[0],active=True)
    assert not calls


def test_explicit_live_chart_before_autowarm(tmp_path):
    c=Control(tmp_path)
    c.register(CODE,DAY,at('09:43').timestamp())
    assert c.work(at('09:44'),['002099','600571'],True)[0]==(CODE,DAY)
    assert not c.work(at('09:44'),['002099','600571'],False)


async def test_no_parquet_on_close_calibrations_alone_suffice(replay,monkeypatch):
    from app.chart_feed.models import BarBatch
    store,clock,history,calls=replay
    clock[0]=at('15:00:12')
    history.extend(map(candle,wm.quote_calibrate.due_minutes(clock[0])))
    worker=Collector(store=store,clock=lambda:clock[0])
    async def daily(code, start, end):
        return BarBatch(code,'1d',[dict(code=code,date=DAY)],{})
    worker.control.register(CODE,DAY,clock[0].timestamp())
    monkeypatch.setattr(worker.provider,'get_daily',daily)
    monkeypatch.setattr(store,'upsert',lambda *a,**kw:1)
    try:
        status=await worker.collect_now(CODE,DAY)
        assert status['status']=='fresh' and status['daily_status']=='ready'
        assert status['rows']==240 and status['source_time']==DAY+' 15:00:00' and not calls
    finally:
        await worker.stop()


async def test_failed_hole_does_not_hide_tail_and_auto_pool_continues(replay,monkeypatch):
    store,clock,history,calls=replay
    worker=Collector(store=store,clock=lambda:clock[0])
    worker.control.register(CODE,DAY,clock[0].timestamp())
    history.append(candle(at('09:48')))
    async def fail(*a,**kw):
        assert not watched_chart.get()
        return dict(ok=False,code=502)
    try:
        with monkeypatch.context() as m:
            m.setattr(wm.liangmai,'chart_request',fail)
            status=await worker.collect_now(CODE,DAY)
        assert status['status']=='fresh' and status['missing_native']==17 and status['reason']
        clock[0]=at('10:03:15')
        worker._automatic={(CODE,DAY)}
        await worker._run.close()
        status=await worker.collect_now(CODE,DAY)
        assert calls==[('094800','100300',False,False)]
        assert status['source_time']==DAY+' 10:03:00'
    finally:
        await worker.stop()


async def test_watch_has_start_while_history_is_stalled(replay,monkeypatch):
    import time
    store,clock,_,_=replay
    worker=Collector(store=store,clock=lambda:clock[0])
    block=asyncio.Event()
    seen=[]
    async def collect(code,day):
        seen.append(code)
        await block.wait()
    async def universe(day):
        return ['600198','600410']
    async def calendar():
        return [DAY]
    try:
        with monkeypatch.context() as m:
            m.setattr(worker,'collect_now',collect)
            m.setattr(worker,'_calendar',calendar)
            m.setattr(worker,'_universe',universe)
            worker._starts.extend([time.monotonic()]*10)
            await asyncio.wait_for(worker.tick(),1)
            await asyncio.sleep(0)
            assert seen==['600198']
            worker.control.register(CODE,DAY,clock[0].timestamp())
            await asyncio.wait_for(worker.tick(),1)
            await asyncio.sleep(0)
            assert seen==['600198',CODE] and len(worker._starts)==12
            await worker.tick()
            assert len(worker._running)==2 and len(worker._starts)==12
    finally:
        await worker.stop()
    assert not worker._running


async def test_calibration_reader_down_does_not_stop_viewed_minute(replay,monkeypatch):
    store,clock,_,calls=replay
    async def offline(*args):
        raise OSError()
    monkeypatch.setattr(wm.quote_calibrate,'read_minutes',offline)
    r=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
    assert r['changed']==18 and not r['missing_native'] and len(calls)==1


async def test_upstream_fault_gets_one_standby_turn(replay,monkeypatch):
    """A stalled VIP source gets one same-catalog retry; the vendor has no second
    native 1m transport (kline_history interval=1 is upstream-500, verified
    2026-12-14), so the standby turn retries kline_vip_history itself."""
    store,clock,history,calls=replay
    seen=[]
    async def flaky(api,params,on_attempt,timeout):
        seen.append(api)
        assert params['interval']=='1' and params['cq']=='n'
        if len(seen)==1:
            return dict(ok=False,code=502)
        t=datetime.strptime(params['st'],'%Y%m%d%H%M%S').replace(tzinfo=SH)
        items=[]
        for _ in range(params['lt']):
            t+=timedelta(minutes=1)
            items.append(dict(code=CODE,t=t.isoformat(),o=11,h=12,l=10,c=11,a=11000,v=10))
        return dict(ok=True,data=items)
    monkeypatch.setattr(wm.liangmai,'chart_request',flaky)
    r=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
    assert seen==[wm.API,wm.FALLBACK_API]
    assert r['changed']==18 and not r['missing_native'] and not r['failure']
    rows=store.read_frequency(CODE,DAY,'1m')
    assert len(rows)==18 and all(row['source']==wm.FALLBACK_API for row in rows)


async def test_local_quota_refusal_never_spends_standby(replay,monkeypatch):
    store,clock,history,calls=replay
    seen=[]
    async def denied(api,params,on_attempt,timeout):
        seen.append(api)
        return dict(ok=False,code=429,_meta=dict(remoteCalls=0,budgetScope='gateway_minute',retryAfterSeconds=7))
    monkeypatch.setattr(wm.liangmai,'chart_request',denied)
    r=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
    assert seen==[wm.API] and r['deferred'] and r['retry']==7 and not r['failure']


async def test_both_sources_down_keeps_honest_failure(replay,monkeypatch):
    store,clock,history,calls=replay
    seen=[]
    async def dead(api,params,on_attempt,timeout):
        seen.append(api)
        return dict(ok=False,code=502)
    monkeypatch.setattr(wm.liangmai,'chart_request',dead)
    r=await wm.repair(store,CODE,DAY,lambda:clock[0],active=True)
    assert seen==[wm.API,wm.FALLBACK_API]
    assert r['failure'] and r['missing_native']==18 and not r['changed']
    assert not store.read_frequency(CODE,DAY,'1m')
