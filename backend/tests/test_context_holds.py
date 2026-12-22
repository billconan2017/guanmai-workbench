import importlib.util
from pathlib import Path
p=Path(__file__).resolve().parents[2]/'scripts/study_context_holds.py'
spec=importlib.util.spec_from_file_location('hold_study',p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def test_common_hold_comparison_excludes_pending_blocked_not_as_zero():
    samples=[{'day':'2026-09-21','code':'600001','paths':[{'hold':1,'status':'reference','net_pct':2},{'hold':2,'status':'reference','net_pct':-3}]},
             {'day':'2026-09-21','code':'600002','paths':[{'hold':1,'status':'reference','net_pct':10},{'hold':2,'status':'blocked'}]}]
    r=m.summarize(samples,(1,2))
    assert r['codes']==['2026-09-21:600001']
    assert [x['mean_net_pct'] for x in r['rows']]==[2,-3]
    assert [x['win_rate'] for x in r['rows']]==[100,0]
    assert m.summarize(samples,(1,2,10))['rows'][0]['mean_net_pct'] is None
