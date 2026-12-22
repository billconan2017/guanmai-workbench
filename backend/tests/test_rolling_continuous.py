import asyncio
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
import pytest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import rolling_continuous as job, rolling_evidence as ev
from app.services import paper_account

DAY='2026-12-21'
AT=datetime.fromisoformat(DAY+'T09:31:00+08:00')


def tick(c='600519',t=AT,**extra):
    return dict(dict(dm=c,t=t.isoformat(),p=10,yc=10,pc=0,v=89123,cje=54367.50),**extra)


@pytest.fixture
def tape(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_ROLLING_ROOT',str(tmp_path))
    with closing(ev.Tape(DAY)) as t:
        yield t


def record(tape, rows, at=AT, publish=AT):
    codes = sorted(set(r['dm'] for r in rows))
    batch = tape.begin(1,at,codes)
    valid = job.base.verified(rows,codes,at)
    tape.finish(batch,at,rows,valid,'ok',lambda:publish)
    return batch


def test_evidence_retains_invalid_and_requires_publish_time(tape):
    assert ev.read_sample(AT)[1]['status']=='missing'
    later = AT+timedelta(milliseconds=5)
    rows=[tick(),tick('600001',v=0),tick('600002',t=AT-timedelta(seconds=21)),
          tick('600003',t=later),tick('600004'),tick('600004'),tick('600005',pc=3)]
    record(tape,rows,publish=later)
    assert ev.read_sample(AT)[0]==[]
    q,info = ev.read_sample(later)
    assert [r['code'] for r in q]==['600519'] and q[0]['v']==89123
    assert info['batches']==1
    assert tape.db.execute('select count(*),sum(accepted) from quotes').fetchone()==(7,1)
    assert tape.db.execute("select cje from quotes where code='600519'").fetchone()==(54367.50,)
    assert ev.read_sample(AT+timedelta(seconds=120))[0]
    assert not ev.read_sample(AT+timedelta(seconds=120.001))[0]
    assert not ev.read_sample(AT+timedelta(days=1))[0]


def test_late_packet_does_not_rewind_source_time(tape):
    record(tape,[tick()])
    later=AT+timedelta(seconds=3)
    record(tape,[tick(t=AT-timedelta(seconds=1),v=100)],at=later,publish=later)
    assert ev.read_sample(later)[0][0]['v']==89123
    tape.begin(9,later,['000001'])
    assert tape.restore()[:2]==(10,later)
    assert ev.read_sample(later)[1]['batches']==2
    assert tape.restore()[2]=={'600519':AT}


def test_calendar_and_uniform_plan(tmp_path,tape,monkeypatch):
    assert job.eligible(DAY,[DAY],AT)
    assert not job.eligible(DAY,[],AT)
    assert not job.eligible(DAY,[DAY],AT.replace(hour=12))
    assert not job.eligible(DAY,[DAY],AT.replace(hour=15))
    assert not job.eligible('2026-12-20',['2026-12-20'],AT-timedelta(days=1))
    roster={str(600000+i) for i in range(5589)}
    run=job.Continuous(DAY,roster,['600519'],tmp_path,tape)
    assert job.IN_FLIGHT==2 and job.INTERVAL==1
    batches=[next(run.plan) for _ in range(280)]
    assert max(map(len,batches))==20 and len(set(sum(batches,[])))==5589
    assert len(sum(batches,[]))==5589
    assert not run.running(AT.replace(hour=11, minute=30))


async def test_attempt_meter_and_resume(tmp_path,tape,monkeypatch):
    monkeypatch.setattr(job.base,'now',lambda:AT)
    run=job.Continuous(DAY,['600519'],[],tmp_path,tape)
    async def reply(api,params,on_attempt,**kwargs):
        assert api=='market_quote_multi' and kwargs['priority']=='rolling'
        on_attempt()
        return dict(ok=True,data=[tick()])
    monkeypatch.setattr(job.base.liangmai,'chart_request',reply)
    monkeypatch.setattr(job.base,'outage',lambda _:False)
    monkeypatch.setattr(job.base.liangmai.snapshot_circuit,'status',lambda:{})
    monkeypatch.setattr(job.base.viewed_quote,'archive',AsyncMock())
    event=asyncio.Event()
    await run.fetch(['600519'],event)
    assert run.wait(AT)>=1 and event.is_set() and run.offset==1
    assert run.latest=={'600519':AT}
    job.base.viewed_quote.archive.assert_not_awaited()
    resumed=job.Continuous(DAY,['600519'],[],tmp_path,tape)
    assert resumed.wait(AT)==1 and resumed.offset==1
    assert resumed.wait(AT+timedelta(seconds=1))==0


async def test_local_reserve_vs_wire_limit(tmp_path,tape,monkeypatch):
    monkeypatch.setattr(job.base,'now',lambda:AT)
    run=job.Continuous(DAY,['600519'],[],tmp_path,tape)
    deny=dict(ok=False,code=429,_meta={'retryAfterSeconds':30,'budgetScope':'rolling_reserve'})
    monkeypatch.setattr(job.base.liangmai,'chart_request',AsyncMock(return_value=deny))
    await run.fetch(['600519'],asyncio.Event())
    assert run.denied==1 and run.offset==0 and run.started==0 and run.pause
    assert not tape.db.execute("select 1 from batches").fetchone()
    run.pause=0
    async def limit(*_,on_attempt,**kwargs):
        on_attempt()
        return dict(ok=False,code=429,_meta={'retryAfterSeconds':30})
    monkeypatch.setattr(job.base.liangmai,'chart_request',limit)
    await run.fetch(['600519'],asyncio.Event())
    assert run.started==1 and run.failures['429']==1 and run.wait(AT)>28
    assert ev.read_sample(AT)[0]==[]


async def test_reference_never_counted_and_minute_cap(tmp_path,tape,monkeypatch):
    monkeypatch.setattr(job.base,'now',lambda:AT)
    run=job.Continuous(DAY,['600519'],['600519'],tmp_path,tape)
    def reference(codes,now):
        assert codes==['600519']
        return dict(status='ready',items=[dict(code='600519',price=5)],reason='batch_time_only')
    monkeypatch.setattr(job.rolling_fallback,'sample',reference)
    run.misses=2
    run.maybe_reference(AT)
    await run.ref_task
    run.maybe_reference(AT+timedelta(seconds=59))
    assert not run.ref_task and tape.db.execute('select count(*) from reference').fetchone()[0]==1
    assert not ev.read_sample(AT)[0] and not run.latest


def test_rolling_sample_matches_original_gate(tape):
    for i in range(50):
        record(tape,[tick(str(600000+20*i+j)) for j in range(20)])
    rows,info=ev.read_sample(AT)
    assert info['batches']==50 and len(rows)==1000
    gate=paper_account.market_gate({'market_snapshot_all':dict(payload=rows,status='local')},AT)
    assert gate['sample']==1000 and not gate.get('data_issue') and not gate['allowed']


def test_sliding_cap_includes_interrupted_attempts_on_resume(tape,tmp_path,monkeypatch):
    for i in range(60):
        tape.begin(i,AT+timedelta(seconds=.8*i),['600519'])
    monkeypatch.setattr(job.base,'now',lambda:AT+timedelta(seconds=50))
    run=job.Continuous(DAY,['600519'],[],tmp_path,tape)
    assert run.wait(job.base.now())==10
    assert run.wait(AT+timedelta(seconds=60))==0


async def test_wire_jitter_recovery_and_stall_no_burst(tape,tmp_path,monkeypatch):
    from types import SimpleNamespace
    elapsed = 0
    monkeypatch.setattr(job,'time',SimpleNamespace(monotonic=lambda:1000+elapsed))
    monkeypatch.setattr(job.base,'now',lambda:AT+timedelta(seconds=elapsed))
    async def reply(*args,on_attempt,**kwargs):
        on_attempt()
        return dict(ok=True,data=[tick(t=job.base.now())])
    monkeypatch.setattr(job.base.liangmai,'chart_request',reply)
    monkeypatch.setattr(job.base,'outage',lambda _:False)
    run=job.Continuous(DAY,['600519'],[],tmp_path,tape)
    for elapsed,waiting in [(0,1),(1.3,.7),(2,1),(3.8,.5),(8,1)]:
        await run.fetch(['600519'],asyncio.Event())
        assert run.wait(job.base.now())==pytest.approx(waiting)
    assert run.started==5
