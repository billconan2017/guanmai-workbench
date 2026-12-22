"""Offline daily research workflow. Never loads a model, starts a server or accesses trading data."""
from datetime import datetime
import gzip
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tools'))
import kronos_research as job
from app.services.experimental_factor import snapshot

DAY = '2026-12-11'
FUTURE = ['2026-12-14','2026-12-15','2026-12-16','2026-12-17','2026-12-18']
DAYS = ['2026-12-10', DAY, *FUTURE, '2026-12-21']
AT = datetime.fromisoformat('2026-12-13T16:01:00+08:00')


def test_closed_sessions_and_late_arrival_window():
    assert job.schedule(DAYS, AT) == (DAY,FUTURE)
    assert job.schedule(DAYS, AT.replace(day=14,hour=8)) == (DAY,FUTURE)
    assert job.schedule(DAYS, AT.replace(day=11,hour=17)) == (DAY,FUTURE)
    with pytest.raises(ValueError,match='交易时段'):
        job.schedule(DAYS, AT.replace(day=14,hour=10))
    with pytest.raises(ValueError,match='尚未收盘'):
        job.schedule(DAYS, AT,'2026-12-13')
    with pytest.raises(ValueError,match='五日'):
        job.schedule(DAYS[:5],AT)
    with pytest.raises(ValueError,match='越界'):
        job.schedule(DAYS,AT.replace(day=31))


def test_selection_wrong_day_and_duplicate_rows(monkeypatch):
    evidence={'window':{'signal_date':DAY}, 'rows':[{'code':'000555'},{'code':'000555'}],
              'observation':{'rows':[{'code':'000555'}]}}
    plans={'items':[{'code':'600198','trade_date':DAY},{'code':'999999','trade_date':'2026-12-14'}]}
    monkeypatch.setattr(job,'local',lambda ep,d: evidence if ep=='preparation' else plans)
    groups,_=job.selection(DAY)
    assert groups=={'candidates':['000555'],'watch':['000555'],'plans':['600198']}
    evidence['window']['signal_date']='2026-12-10'
    with pytest.raises(ValueError,match='尚未生成'):
        job.selection(DAY)


@pytest.fixture
def offline(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_KRONOS_DAILY',str(tmp_path))
    monkeypatch.setenv('GUANMAI_K0_RESULTS',str(tmp_path/'unrelated'))
    monkeypatch.setattr(job,'selection',lambda d:({'watch':['600198'],'candidates':['000555','600198'],'plans':[]},[]))
    monkeypatch.setattr(job,'now',lambda: AT)
    monkeypatch.setattr(job.model,'WEIGHTS',{})
    monkeypatch.setattr(job,'digest',lambda p:'test-digest')
    monkeypatch.setattr(job,'features',lambda *args:([('600198',[DAY],[[1,1,1,1,1,1]])],{'000555':'不足400根'}))
    monkeypatch.setattr(job,'infer',lambda *args:({'600198':dict(close=1,path=[1]*5,factor=0)},[],{}))
    return tmp_path


def test_research_only_idempotent_atomic_and_checkable(offline,monkeypatch):
    a=job.run(offline, DAY, DAYS, FUTURE)
    assert a['backfilled'] and a['status']=='partial' and a['available_at']==AT.isoformat()
    doc=snapshot(DAY)
    assert doc['day']==DAY and doc['research_only'] and doc['items']=={'600198':0}
    assert 'actual' not in str(doc) and 'predictions' not in doc
    folder=offline/'runs'/DAY/a['run_id']
    with gzip.open(folder/'evidence.json.gz') as stream:
        assert json.load(stream)['inputs'][0][0]=='600198'
    assert snapshot('2026-12-10')['status']=='missing'
    assert job.run(offline,DAY,DAYS,FUTURE,True)['same_predictions']==1
    monkeypatch.setattr(job,'infer',lambda *x:pytest.fail('unchanged snapshots must not infer twice'))
    assert job.run(offline,DAY,DAYS,FUTURE)['status']=='reused_partial'
    monkeypatch.setattr(job,'features',lambda *x:([],{}))
    with pytest.raises(ValueError,match='未发布'):
        job.run(offline,DAY,DAYS,FUTURE)
    assert snapshot(DAY)==doc


def test_no_date_leak_or_generated_time_forgery(offline):
    job.run(offline,DAY,DAYS,FUTURE)
    path=offline/'factors'/(DAY+'.json')
    raw=json.loads(path.read_text())
    for patch in [{'day':'2026-12-10'}, {'available_at':'2026-12-11T08:00:00+08:00'},
                  {'available_at':'2099-01-01T16:30:00+08:00'},{'backfilled':False},
                  {'items':{'600198':float('nan')}}, {'research_only':False}]:
        path.write_text(json.dumps({**raw,**patch}))
        assert snapshot(DAY)['status']=='missing'
    path.write_text(json.dumps({**raw,'actual':.3,'predictions':{}}))
    assert 'actual' not in snapshot(DAY) and 'predictions' not in snapshot(DAY)


def test_research_missing_symbols_recovered_without_overwriting_first_run(offline,monkeypatch):
    a=job.run(offline,DAY,DAYS,FUTURE)
    monkeypatch.setattr(job,'features',lambda *x:([('600198',[],[]),('000555',[],[])],{}))
    monkeypatch.setattr(job,'infer',lambda *x:({'600198':{'factor':.05},'000555':{'factor':.01}},[],{}))
    monkeypatch.setattr(job,'now',lambda:AT.replace(minute=5))
    second=job.run(offline,DAY,DAYS,FUTURE)
    assert second['status']=='ready' and second['run_id']!=a['run_id']
    assert snapshot(DAY)['items']['000555']==.01
    assert json.loads((offline/'runs'/DAY/a['run_id']/'result.json').read_text())['items']=={'600198':0}
    assert job.run(offline,DAY,DAYS,FUTURE)['status']=='reused'

def test_scheduled_catchup_tracks_only_attempted_days_and_isolates_failures(tmp_path,monkeypatch):
    calls=[]
    def work(root,day,days,future):
        calls.append(day)
        if day==DAY and len(calls)==1:
            raise FileNotFoundError("no input")
        return dict(day=day,status='ready')
    monkeypatch.setattr(job,'run',work)
    assert job.scheduled(tmp_path,DAYS,AT)[0]['status']=='failed'
    assert (tmp_path/'pending'/(DAY+'.json')).exists()
    assert job.scheduled(tmp_path,DAYS,AT.replace(day=14,hour=10))==[{'status':'skipped_session'}]
    reports=job.scheduled(tmp_path,DAYS,AT.replace(day=14,hour=18))
    assert [r['day'] for r in reports]==['2026-12-14',DAY]
    assert calls==[DAY,'2026-12-14',DAY]
    assert not (tmp_path/'pending'/(DAY+'.json')).exists()
