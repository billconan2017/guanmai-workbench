import importlib.util
from pathlib import Path
spec=importlib.util.spec_from_file_location('sample_iteration',Path(__file__).resolve().parents[2]/'scripts/iterate_sample_strategy.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def bars():
 return {d:dict(o=10,h=11,l=9,c=10) for d in ('2026-01-05','2026-01-06','2026-01-07','2026-01-08')}

def test_t1_and_boundary_purge():
 b=bars();b['2026-01-06']['c']=11;b['2026-01-07']['c']=10.5
 p=m.POLICIES[0]
 r=m.outcome(b,'2026-01-05',['2026-01-06','2026-01-07'],p,'2026-01-31','000001')
 assert r['entry_day']=='2026-01-06' and r['exit_day']=='2026-01-07'
 assert abs(r['net_pct']-4.6)<1e-8
 assert m.outcome(b,'2026-01-05',['2026-01-06','2026-01-07'],p,'2026-01-06','000001')['status']=='purged_boundary'

def test_missing_and_blocked_are_not_zero_profit():
 b=bars();b.pop('2026-01-07');p=m.POLICIES[0]
 assert m.outcome(b,'2026-01-05',['2026-01-06','2026-01-07'],p,'2026-01-31','000001')['status']=='missing'
 b=bars();b['2026-01-07']=dict(o=10,h=10,l=10,c=10)
 assert m.outcome(b,'2026-01-05',['2026-01-06','2026-01-07'],p,'2026-01-31','000001')['status']=='blocked_proxy'

def test_same_bar_stop_target_is_conservative_and_no_same_day_exit():
 b=bars();p=dict(hold=1,target=.05,stop=.03)
 r=m.outcome(b,'2026-01-05',['2026-01-06','2026-01-07'],p,'2026-01-31','000001')
 assert r['ambiguous'] and r['net_pct']==-3.4 and r['exit_day']=='2026-01-07'
