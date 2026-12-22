"""Candidate collection scheduling. No market connection or database is used."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import quote_calibrate as q
from app.services.data_evidence import SH


@pytest.fixture
def rig(monkeypatch):
    state=SimpleNamespace(now=datetime(2026,12,14,9,36,5,tzinfo=SH),pool=[],ticks=[],local={},
                          calls=[],active=0,high=0,hook=None)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return state.now
    monkeypatch.setattr(q,'datetime',Clock)
    for name in ('attempted','queued_timeout','window_turns','failures','circuit'):
        monkeypatch.setattr(q,name,{})
    monkeypatch.setattr(q,'recent_starts',q.deque())
    monkeypatch.setattr(q,'next_remote',None)
    for name in ('seed_local','restore_partitions','save_minutes','save_pulse','record_gap'):
        monkeypatch.setattr(q,name,AsyncMock())
    monkeypatch.setattr(q,'stored_calendar',AsyncMock(return_value=['2026-12-14']))
    async def candidates(*args):
        return state.pool,state.ticks
    async def read(codes,*args):
        return {c:state.local.get(c,[]) for c in codes}
    async def wire(api,params,*,timeout,on_attempt,priority):
        assert priority=='calibration'
        code=params.get('code') or params['full_code'][:6]
        state.calls.append((api,code,params))
        state.active+=1
        state.high=max(state.high,state.active)
        try:
            await asyncio.sleep(0)
            if state.hook:
                response=await state.hook(api,code,on_attempt)
                if response is not None:
                    return response
            on_attempt()
            end=datetime.strptime(params['et'],'%Y%m%d%H%M%S').replace(tzinfo=SH)
            return dict(ok=True,data=[dict(code=code,t=(end-timedelta(minutes=i)).isoformat(),
                          o=10,h=10,l=10,c=10,v=1,a=1000) for i in range(params['lt'])])
        finally:
            state.active-=1
    monkeypatch.setattr(q,'candidates',candidates)
    monkeypatch.setattr(q,'read_minutes',read)
    monkeypatch.setattr(q.liangmai,'chart_request',wire)
    return state


@pytest.mark.parametrize('hour,minute,end', [(11,31,'113000'),(15,2,'150000')])
async def test_missing_tail_is_repaired_only_after_session(rig,hour,minute,end):
    rig.now=rig.now.replace(hour=hour,minute=minute)
    rig.pool=['603191','600198']
    rig.ticks=rig.pool
    rows=[dict(t=t.isoformat()) for t in q.due_minutes(rig.now)]
    rig.local={'603191':rows[:-4],'600198':rows}
    await q.collect(rig.now)
    assert not rig.calls
    await q.collect(rig.now,settle=True)
    assert len(rig.calls)==1
    api,code,p=rig.calls[0]
    assert (api,code,p['lt'],p['et'][-6:])==('kline_vip_history','603191',4,end)
    assert q.save_minutes.await_args.args[1]==rig.now
    assert len(q.save_minutes.await_args.args[2])==4
    assert not q.save_pulse.called


async def test_repair_does_not_run_during_trading_or_holidays(rig,monkeypatch):
    rig.pool=['603191']
    await q.collect(rig.now,settle=True)
    monkeypatch.setattr(q,'stored_calendar',AsyncMock(return_value=[]))
    await q.collect(rig.now.replace(hour=11,minute=37),settle=True)
    assert not rig.calls


async def test_first_wave_reaches_tail_despite_one_timeout(rig):
    rig.pool=[f'{i:06}' for i in range(21)]+['603191','603370','605179']
    assert rig.pool.index('603191')==21
    assert ('cal','603191') not in q.plan(rig.pool,[],rig.now)  # old slice
    async def hook(api,code,mark):
        if code==rig.pool[0]:
            mark()
            raise asyncio.TimeoutError
    rig.hook=hook
    await q.collect(rig.now)
    minutes=[code for api,code,_ in rig.calls if api=='kline_vip_history']
    assert minutes==rig.pool and rig.high==1
    assert not any(api=='market_tick_today' for api,_,_ in rig.calls)
    assert any(call.args[0]=='603191' for call in q.save_minutes.await_args_list)
    assert q.record_gap.await_args_list[0].args[0]=='calibration_1m'
    await q.collect(rig.now+timedelta(seconds=15))
    assert len([api for api,_,_ in rig.calls if api=='kline_vip_history'])==24


async def test_reserve_last_slot_and_rotate_without_starvation(rig):
    rig.pool=[f'{i:06}' for i in range(61)]
    rig.local={rig.pool[0]:[dict(t='2026-12-14T09:31:00+08:00')]}
    q.recent_starts.extend([rig.now-timedelta(seconds=1)]*59)
    await q.collect(rig.now)
    assert [c for _,c,_ in rig.calls]==[rig.pool[1]]  # unseeded before seeded
    assert len(q.recent_starts)==60
    rig.now+=timedelta(seconds=59)
    await q.collect(rig.now)
    assert len(rig.calls)==60
    assert sum(code==rig.pool[1] for api,code,_ in rig.calls if api=='kline_vip_history')==1
    assert not any(api=='market_tick_today' for api,_,_ in rig.calls)
    rig.now+=timedelta(seconds=61)
    await q.collect(rig.now)
    assert {c for api,c,_ in rig.calls if api=='kline_vip_history'}==set(rig.pool[:60])
    assert rig.high==1


async def test_queue_timeout_before_wire_rotates_without_faking_calls(rig):
    rig.pool=['600001','600002','600003','600004']
    async def timeout(*args):
        rig.now+=timedelta(seconds=61)
        raise asyncio.TimeoutError
    rig.hook=timeout
    await q.collect(rig.now)
    # One lane serialises the round: the first timeout ends it after one turn.
    assert not q.attempted and not q.recent_starts and not q.record_gap.called
    assert [c for _,c,_ in rig.calls]==rig.pool[:1]
    rig.hook=None
    rig.calls.clear()
    await q.collect(rig.now)
    # The timed-out symbol never claimed a physical start; it rotates behind the unseen ones.
    assert [c for _,c,_ in rig.calls]==rig.pool[1:]+rig.pool[:1]


async def test_cooldown_no_new_dispatch_and_lunch_no_call(rig):
    rig.pool=['600001','600002','600003','600004']
    async def denied(api,code,mark):
        return dict(ok=False,code=429,_meta=dict(remoteCalls=0,retryAfterSeconds=22))
    rig.hook=denied
    await q.collect(rig.now)
    assert len(rig.calls)<=2 and not q.recent_starts and not q.record_gap.called
    rig.calls.clear()
    rig.now+=timedelta(seconds=21)
    await q.collect(rig.now)
    rig.now=rig.now.replace(hour=11,minute=30)
    await q.collect(rig.now)
    assert not rig.calls


def test_last_completed_bucket_first_without_defeating_rotation(rig):
    closed=rig.now.replace(minute=35,second=0)
    due=set(q.due_minutes(rig.now))
    jobs=[('cal','000001'),('cal','000002'),('cal','000003')]
    present={'000001':due-{max(due)},'000002':due-{closed},'000003':set()}
    q.attempted[jobs[-1]]=closed
    assert q._pending_order(jobs,present,due)==[jobs[1],jobs[0],jobs[2]]


def test_live_slice_repairs_disjoint_holes_once_with_true_range_and_preserves_old_turn(rig):
    now=rig.now.replace(hour=10,minute=46)
    due=q.due_minutes(now)
    missing=[due[0],due[-6],due[-2],due[-1]]
    present=set(due)-set(missing)
    query,slots,turn=q._live_slice(now,present,now-timedelta(minutes=2),(True,None))
    assert query==due[-6:] and slots==missing[1:]
    assert q.minute_request('002045','kline_vip_history',query)['lt']==6
    assert q._live_slice(now,present,now,turn)[:2]==([due[0]],[due[0]])
    after=now.replace(hour=13,minute=6)
    query,slots,_=q._live_slice(after,set(),None,None)
    assert len(query)==len(slots)==6 and query[0].hour==13


async def test_slow_wire_uses_only_two_reserved_slots_without_duplicate_starts(rig,monkeypatch):
    rig.pool=['600001','600002','600003','600004']
    monkeypatch.setattr(q,'SLOW_SWEEP_SECONDS',.005)
    async def slow(api,code,mark):
        mark()
        await asyncio.sleep(.035)
        return dict(ok=True,data=[])
    rig.hook=slow
    await q.collect(rig.now)
    assert [c for _,c,_ in rig.calls]==rig.pool and rig.high==2
    assert len(q.recent_starts)==4


async def test_slow_sweep_does_not_spend_reserved_last_permit_twice(rig,monkeypatch):
    rig.pool=['600001','600002','600003']
    q.recent_starts.extend([rig.now-timedelta(seconds=1)]*59)
    monkeypatch.setattr(q,'SLOW_SWEEP_SECONDS',.005)
    async def slow(api,code,mark):
        mark()
        await asyncio.sleep(.03)
        return dict(ok=True,data=[])
    rig.hook=slow
    await q.collect(rig.now)
    assert len(rig.calls)==1 and len(q.recent_starts)==60


async def test_local_rejection_does_not_open_upstream_circuit(rig):
    rig.pool=['000001','000002','000003']
    async def unavailable(*args):
        return dict(ok=False,code='local_unavailable',_meta=dict(remoteCalls=0))
    rig.hook=unavailable
    await q.collect(rig.now)
    assert len(rig.calls)==1 and not q.failures and not q.circuit and not q.attempted
    assert not q.record_gap.called
    rig.now+=timedelta(seconds=15)
    rig.hook=None
    await q.collect(rig.now)
    assert [c for _,c,_ in rig.calls[1:]]==['000002','000003','000001']


async def test_real_failed_requests_still_open_three_minute_circuit(rig):
    rig.pool=['000001','000002','000003','000004']
    async def offline(api,code,mark):
        mark()
        return dict(ok=False,code=502,_meta=dict(remoteCalls=1))
    rig.hook=offline
    await q.collect(rig.now)
    assert len(rig.calls)==3 and q.circuit['kline_vip_history']==rig.now+timedelta(minutes=3)
    rig.now+=timedelta(seconds=65)
    await q.collect(rig.now)
    assert len(rig.calls)==3


def test_latest_then_rotate_old_holes_without_lunch_crossing(rig):
    clock=rig.now.replace(hour=13,minute=15)
    all_slots=q.due_minutes(clock)
    known=set(all_slots[4:10]+all_slots[20:116])
    turn=None
    starts=[]
    for _ in range(6):
        slots,turn=q.calibration_window(clock,known,turn)
        q.minute_request('603191','kline_vip_history',slots)
        starts.append(slots[0].strftime('%H:%M'))
    assert starts==['13:01','09:31','13:01','09:41','13:01','11:27']
    tail,_=q.calibration_window(clock.replace(hour=11,minute=24),set())
    assert len(tail)==60 and tail[-1].strftime('%H:%M')=='11:24'
