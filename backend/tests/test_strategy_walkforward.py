from pathlib import Path
import importlib.util
p=Path(__file__).resolve().parents[2]/'scripts/optimize_strategy_walkforward.py'
spec=importlib.util.spec_from_file_location('walkforward',p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def row(day='2025-06-27',exit='2025-07-01',net=2,status='reference'):
 return {'day':day,'features':{'gate':'confirmed','body_pct':2,'close_location':.8},'height':1,'positive_lhb':True,'sector_count':3,'heat_nonshrinking':True,'exit_dates':{'1':exit},'paths':{'1':{'status':status,'net_pct':net}}}

def test_training_purges_labels_at_and_after_validation_boundary():
 rs=[row(exit='2025-06-30'),row(exit='2025-07-01'),row(exit='2025-07-02')]
 assert m.train_rows(rs,'2025-01-01','2025-07-01',1)==rs[:1]

def test_future_return_does_not_change_rule_acceptance():
 a=row(net=-20);b=row(net=20)
 for policy,_ in m.POLICIES:assert m.accepts(a,policy)==m.accepts(b,policy)
 a['heat_nonshrinking']=None
 assert not m.accepts(a,'composite')
 a['features']['gate']='rejected'
 assert not any(m.accepts(a,policy) for policy,_ in m.POLICIES)

def test_unresolved_not_counted_as_zero_and_stress_kept_separate():
 a=m.evaluate([row(net=2),row(status='blocked_proxy')],'baseline',1)
 assert a['count']==1 and a['selected']==2 and a['unresolved']==1
 assert a['mean_net_pct']==2 and a['stress_cost_mean']==1.6
 assert a['unresolved_minus20_scenario']==-9
 assert m.validation_reasons(None)

def test_sector_and_heat_only_use_signal_day_and_prior_calendar_day():
 cal=['2025-01-02','2025-01-03','2025-01-06','2025-01-07','2025-01-08','2025-01-09','2025-01-10']
 raw={'daily_trades':[{'day':'2025-01-03','code':'000001','sector':'科技、通信','height':1}], 'minute_trades':[{'state':'reconstructed','signal_day':'2025-01-03','day':'2025-01-06','code':'000001','sector':'科技、通信'}]}
 a=m.prepare(raw,cal)[0]
 raw['daily_trades'] += [{'day':'2025-01-07','code':str(i),'sector':'科技','height':1} for i in range(10)]
 b=m.prepare(raw,cal)[0]
 assert a==b and a['sector_count']==1 and a['heat_nonshrinking'] is None
 assert a['exit_dates']['1']=='2025-01-07'
