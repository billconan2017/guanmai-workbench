import asyncio
from datetime import datetime, timedelta
from itertools import islice
import json
import os
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts import rolling_quotes as job
from app.services import market_feed

DAY='2026-12-14'
AT=datetime.fromisoformat(DAY+'T10:15:05').replace(tzinfo=job.SH)


def tick(c='600079',at=AT,**kw):
    return dict(dict(dm=c,t=at.isoformat(),p=10,pc=0,yc=10,v=5),**kw)


def test_only_real_identifiable_current_quotes():
    cs=['600079','000001']
    raw=[tick(),tick('000001',AT-timedelta(seconds=20)),tick('600519')]
    assert len(job.verified(raw,cs,AT))==2
    assert len(job.verified([*raw,tick()],cs,AT))==1
    for row in [tick(v=0),tick(pc=5),tick(p=None),tick(t='bad'),tick(ts_code='000001.SZ'),
                tick(code='000001'),tick(dm='600079.SZ'),
                tick(at=AT+timedelta(seconds=1)),tick(at=AT-timedelta(seconds=21)),
                tick(at=AT-timedelta(days=1))]:
        assert not job.verified([row],cs,AT)


def test_plan_rotates_without_starving_roster():
    cs={str(600000+i) for i in range(5589)}
    focus=sorted(cs)[:31]
    batches=list(islice(job.batch_plan(DAY,cs,focus),320))
    assert batches[0]==focus[:20] and batches[9]==focus[20:]
    assert all(1<=len(b)<=20 and len(set(b))==len(b) for b in batches)
    assert set().union(*batches)==cs
    resumed=job.batch_plan(DAY,cs,focus,offset=8)
    assert next(resumed)==focus[:20]
    assert next(resumed)==batches[10]


def test_restart_continues_the_rotation_and_expires_old_quotes(tmp_path,monkeypatch):
    cs={'000001','600079'}
    monkeypatch.setattr(job,'now',lambda:AT)
    old=job.Run(DAY,cs,[],tmp_path)
    old.offset=7
    old.latest={'000001':AT-timedelta(seconds=180),'600079':AT}
    old.report(False)
    resume=job.Run(DAY,cs,[],tmp_path)
    assert resume.offset==7 and resume.latest==old.latest
    resume.report(True)
    assert json.loads(resume.file.read_bytes())['fresh_n']==1
    assert not job.Run('2026-12-15',cs,[],tmp_path).latest


def test_success_wait_does_not_restart_the_clock_on_response_or_midnight():
    meta={'roundStartedAt':(AT-timedelta(seconds=67)).isoformat(),
          'providerAttemptedAt':(AT-timedelta(seconds=33)).isoformat()}
    assert market_feed._success_wait(meta,AT)==27
    assert market_feed._success_wait(meta,AT+timedelta(seconds=27))==0
    assert market_feed._success_wait({},AT)==0
    assert market_feed._success_wait(meta,AT-timedelta(days=1))==0


def test_outage_only_and_expires(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_HEALTH_ROOT',str(tmp_path))
    j=job.Run(DAY,{'600079'},[],tmp_path)
    assert not job.outage(dict(failures=1,error_code='502'))
    for code in (429,'60036','403','circuit_state_unavailable'):
        assert not job.outage(dict(failures=2,error_code=code))
    monkeypatch.setattr(job.liangmai.snapshot_circuit,'status',lambda:dict(failures=2,error_code='502'))
    monkeypatch.setattr(job,'now',lambda:AT)
    assert j.running(AT)
    assert not j.running(AT.replace(hour=11,minute=30))
    assert not j.running(AT.replace(hour=15))
    assert not j.running(AT+timedelta(days=1))
    j.latest.update({'600079':AT,'000001':AT-timedelta(seconds=40),'600519':AT-timedelta(seconds=121)})
    j.report(True)
    summary=market_feed.rolling_status(AT)
    assert summary['fresh_n']==2 and summary['same_minute_n']==1 and summary['active']
    assert market_feed.rolling_status(AT+timedelta(seconds=31))['fresh_n']==0
    assert '600079' not in j.file.read_text()


def test_one_bad_round_falls_back_only_after_source_expiry(monkeypatch):
    monkeypatch.setattr(job,'now',lambda:AT)
    state=dict(failures=1,error_code='502',last_source_at=(AT-timedelta(seconds=120)).isoformat())
    assert not job.outage(state)
    state['last_source_at']=(AT-timedelta(seconds=121)).isoformat()
    assert job.outage(state)
    for value in (dict(error_code='429'),dict(failures=0)):
        assert not job.outage({**state,**value})


async def test_closed_calendar_and_recovery_no_transport(monkeypatch,tmp_path):
    monkeypatch.setenv('GUANMAI_HEALTH_ROOT',str(tmp_path))
    monkeypatch.setattr(job,'now',lambda:AT)
    monkeypatch.setattr(job.liangmai.snapshot_circuit,'status',lambda:dict(failures=2,error_code='502'))
    monkeypatch.setattr(job,'stored_calendar',AsyncMock(return_value=[]))
    monkeypatch.setattr(job,'scope',AsyncMock())
    monkeypatch.setattr(job.liangmai,'close',AsyncMock())
    monkeypatch.setattr(job.engine.__class__,'dispose',AsyncMock())
    await job.main(0)
    job.scope.assert_not_awaited()
    monkeypatch.setattr(job.liangmai.snapshot_circuit,'status',lambda:dict(failures=0))
    j=job.Run(DAY,{'600079'},[],tmp_path)
    assert not j.running(AT)


async def test_yield_to_budget_and_stop_on_429(tmp_path,monkeypatch):
    monkeypatch.setattr(job,'now',lambda:AT)
    j=job.Run(DAY,{'600079'},[],tmp_path,pilot=1)
    monkeypatch.setattr(job.liangmai._attempt_budget,'capacity',lambda at:dict(available=30))
    request=AsyncMock()
    monkeypatch.setattr(job.liangmai,'chart_request',request)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(j.worker(),.05)
    request.assert_not_awaited()
    monkeypatch.setattr(job.liangmai._attempt_budget,'capacity',lambda at:dict(available=31))
    async def deny(api,params,timeout,on_attempt,priority):
        assert priority=='rolling'
        on_attempt()
        return dict(ok=False,code=429,_meta=dict(retryAfterSeconds=60))
    request.side_effect=deny
    await j.worker()
    assert j.pause>job.time.monotonic()+57 and not j.latest
    request.assert_awaited_once()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_real_archive_is_idempotent_and_no_snapshot_write(tmp_path,monkeypatch):
    monkeypatch.setattr(job,'now',lambda:AT)
    monkeypatch.setattr(job.liangmai._attempt_budget,'capacity',lambda at:dict(available=170))
    async def deliver(api,params,timeout,on_attempt,priority):
        assert priority=='rolling'
        assert api=='market_quote_multi' and params==dict(stock_codes='600079')
        on_attempt()
        return dict(ok=True,data=[tick()])
    monkeypatch.setattr(job.liangmai,'chart_request',deliver)
    async with job.engine.connect() as db:
        snapshot=text("SELECT count(*) FROM wb_evidence_history WHERE api='market_snapshot_all'")
        before=await db.scalar(snapshot)
    j=job.Run(DAY,{'600079'},[],tmp_path,pilot=2)
    await j.worker()
    assert j.started==2 and j.latest=={'600079':AT}
    async with job.engine.connect() as db:
        rows=(await db.execute(text("SELECT quote_at,source FROM wb_quote_observations WHERE code='600079' AND quote_at=:t"),{'t':AT})).all()
        assert len(rows)==1 and rows[0].source=='market_quote_multi'
        assert await db.scalar(snapshot)==before


def test_atomic_rolling_reserve_and_existing_quota(tmp_path):
    from app.liangmai.attempt_budget import AttemptBudget
    meter=AttemptBudget(tmp_path/'shared',lambda:AT,peak_rate=80)
    other=AttemptBudget(tmp_path/'shared',lambda:AT,peak_rate=80)
    while meter.capacity(AT)['available']>30:
        assert meter.start(job.API,'rolling') is None
    assert other.start(job.API,'rolling')[0]=='rolling_reserve'
    assert other.start('market_snapshot_all','standard') is None
    assert other.start(job.API,'standard') is None


def test_rolling_cannot_borrow_other_lanes_across_processes(tmp_path):
    from app.liangmai.attempt_budget import AttemptBudget
    first=AttemptBudget(tmp_path/'shared',lambda:AT)
    second=AttemptBudget(tmp_path/'shared',lambda:AT)
    for i in range(60):
        assert (first if i%2 else second).start(job.API,'rolling') is None
    assert first.start(job.API,'rolling')[0]=='rolling_minute'
    assert second.start('market_snapshot_all','standard') is None


async def test_wire_limit_never_steals_shared_or_protected_slots(tmp_path):
    from contextlib import AsyncExitStack
    from app.liangmai.bucket import GatewaySlots
    slots=GatewaySlots(tmp_path)
    async with AsyncExitStack() as held:
        for lane in ('rolling','rolling','shared','shared','shared','snapshot','watched_chart','intraday_panel',
                     'calibration','calibration'):
            async with asyncio.timeout(.5):
                await held.enter_async_context(slots.take(True,lane=lane))
        for lane in ('rolling','calibration'):
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(.08):
                    await held.enter_async_context(GatewaySlots(tmp_path).take(True,lane=lane))


async def test_rolling_rejects_invalid_batch_without_transport():
    for codes in (','.join(str(600000+i) for i in range(21)),'A','000001,000001'):
        with pytest.raises(ValueError):
            await job.liangmai.chart_request(job.API,dict(stock_codes=codes),priority='rolling',timeout=2,on_attempt=None)
