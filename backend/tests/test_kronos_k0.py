"""Isolated metric, time-boundary and qualification tests. No inference, database or GPU."""
from datetime import date,timedelta
import importlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tools'))
from kronos_k0_data import DAILY_REPORT, Prices, p1_gate
from kronos_k0_metrics import analyze, market_regime, rank_ic, ranks, summarize


def row(day,code,p,y,h=5):
    return dict(day=day,code=code,horizon=h,predicted=p,actual=y,regime='30–80',industry='医药')


def test_rank_ties_groups_and_benchmark():
    assert ranks([2,1,1,4])==[2,.5,.5,3]
    rows=[row('A',str(i),i,i/10) for i in range(5)]
    assert rank_ic(rows)==pytest.approx(1)
    assert rank_ic([row('A','a',1,1),row('A','b',1,2)]) is None
    r=summarize(rows)
    assert r['top']==pytest.approx(.4) and r['middle']==pytest.approx(.2) and r['bottom']==0
    assert r['top_excess']==pytest.approx(.2)
    flat=summarize([{**v,'predicted':1} for v in rows])
    assert flat['top']==pytest.approx(flat['bottom'])
    assert flat['top_excess']==pytest.approx(0)


def test_ic_t_is_over_dates_and_missing_slices_not_pooled():
    one=[row('A',str(i),i,i/10) for i in range(30)]
    two=[row('B',str(i),-i,i/10) for i in range(4)]
    out=summarize(one+two)
    assert out['ic']==pytest.approx(0)
    assert out['positive_fraction']==.5
    assert out['t']==pytest.approx(0)
    assert [market_regime(v) for v in (None,29,30,80,81)]==[None,'<30','30–80','30–80','>80']
    out=analyze(one+two,{},None,['A','B'])
    assert not out['complete'] and not out['pass_k0']
    assert not out['checks']['ic_10'] and not out['checks']['latency']
    assert '医药' in out['horizons'][5]['by_industry']


def test_feature_adjustment_anchors_on_cutoff_and_never_uses_future():
    start=date(2024,1,1)
    ds=[(start+timedelta(days=i)).isoformat() for i in range(410)]
    bars={d:(10,12,8,11,100,1000,1. if i<399 else 2.) for i,d in enumerate(ds)}
    source=object.__new__(Prices)
    source.series=lambda code:bars
    days,vals=source.features('000555.SZ',ds[399])
    assert days==ds[:400] and vals[0]==[5,6,4,5.5,100,1000] and vals[-1][3]==11
    bars[ds[400]]=(100,100,100,100,100,1000,6.)
    assert source.features('000555.SZ',ds[399])==(days,vals)
    assert source.actual_path('000555.SZ',ds[399],[ds[400]])==[300.]
    del bars[ds[400]]
    with pytest.raises(ValueError,match='标签'):
        source.actual_path('000555.SZ',ds[399],[ds[400]])


def test_prerequisite_does_not_treat_processed_empty_subset_as_complete(tmp_path):
    assert len(p1_gate(tmp_path)[1])==1
    dataset,start,end=DAILY_REPORT.rsplit('_',2)
    record=dict(dataset=dataset,start=start,end=end,processed_all=True,target_met=True,
                scope=5587,pending_jobs=0,series_at_end=1,complete_pct=100)
    (tmp_path/(DAILY_REPORT+'.json')).write_text(json.dumps(record))
    assert any('日线覆盖' in r for r in p1_gate(tmp_path)[1])
    record.update(series_at_end=5587)
    (tmp_path/(DAILY_REPORT+'.json')).write_text(json.dumps(record))
    assert p1_gate(tmp_path)[1]==[]


def test_no_runtime_or_outcome_read_if_gates_block(monkeypatch,tmp_path):
    tool=importlib.import_module('kronos_k0')
    monkeypatch.setattr(tool,'load_runtime',lambda:pytest.fail('model loaded while incomplete'))
    assert tool.run([],[],dict(cuts=[],blocked_reasons=['测试缺口']),tmp_path)==2
    summary=json.loads((tmp_path/'metrics.json').read_text())
    assert summary['status']=='blocked' and 'horizons' not in summary
    assert not list(tmp_path.glob('*.png'))


def test_offline_display_is_dated_and_excludes_realized_labels(tmp_path,monkeypatch):
    from app.services.experimental_factor import snapshot
    from kronos_k0 import publish_factors
    monkeypatch.setenv('GUANMAI_K0_RESULTS',str(tmp_path))
    assert snapshot('2026-09-16')['status']=='missing'
    publish_factors(tmp_path,[dict(day='2026-09-16',horizon=5,code='600198.SH',predicted=.03,actual=-.06)])
    result=snapshot('2026-09-16')
    assert result['kind']=='retrospective' and result['items']=={'600198':.03}
    assert 'actual' not in str(result) and snapshot('2026-09-17')['items']=={}


def test_s5_freeze_requires_three_consecutive_verified_sessions(tmp_path, monkeypatch):
    from kronos_k0 import data_gate_reason
    days=['2026-12-08','2026-12-09','2026-12-10']
    monkeypatch.setenv('GUANMAI_GATE_ROOT',str(tmp_path))
    path=tmp_path/'2026-12-10.json'
    assert data_gate_reason(days,days[-1])
    proof=dict(anchor=days[-1],three_days_pass=True,passing_days=3,days=[dict(day=d) for d in days])
    path.write_text(json.dumps(proof))
    assert data_gate_reason(days,days[-1]) is None
    proof['days'][0]['day']='2026-12-07'
    path.write_text(json.dumps(proof))
    assert data_gate_reason(days,days[-1])
