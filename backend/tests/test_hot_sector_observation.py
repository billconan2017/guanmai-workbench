from app.services.hot_sector_observation import decide
from pathlib import Path
import importlib.util
p=Path(__file__).resolve().parents[2]/'scripts/study_hot_sector_exits.py'
spec=importlib.util.spec_from_file_location('hotstudy',p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def context(**kw):
 return dict(sector_count=3,peak_sector_count=5,market_count=80,initial_market_count=100,core_strong=True,**kw)

def test_hot_sector_allows_observation_but_never_overrides_individual_risk():
 args=dict(entry=10,close=10.3,peak_close=10.4,held=1,**context())
 assert decide(**args)['state']=='observe'
 assert decide(**{**args,'close':9.4})['state']=='stock_risk'
 assert decide(**{**args,'close':10,'peak_close':11})['state']=='stock_risk'
 assert decide(**{**args,'held':4})['state']=='time_limit'

def test_retreat_missing_and_core_weak_are_distinct():
 args=dict(entry=10,close=10.3,peak_close=10.4,held=1,**context())
 for key,value,state in [('sector_count',2,'sector_cooling'),('market_count',59,'market_cooling'),('core_strong',False,'core_weak'),('core_strong',None,'unknown')]:
  assert decide(**{**args,key:value})['state']==state

def test_close_decision_exits_next_open_and_respects_t1():
 cal=['2025-01-02','2025-01-03','2025-01-06']
 def bar(o,c,pc):return {'o':o,'c':c,'h':max(o,c)+.1,'l':min(o,c)-.1,'pc':pc}
 bs={cal[0]:bar(10,9.4,10),cal[1]:bar(9.2,9.5,9.4)}
 r={'day':cal[0],'code':'600001','entry_price':10}
 called=[]
 def ctx(day):called.append(day);return context()
 out=m.simulate(r,'hot',cal,bs,ctx)
 assert out['decision_day']==cal[0] and out['exit_day']==cal[1] and out['exit_price']==9.2
 assert out['exit_reason']=='stock_risk' and called==[cal[0]]
 # Changing a future close must not revise the already frozen decision or next-open price.
 bs[cal[1]]=bar(9.2,10.5,9.4)
 assert m.simulate(r,'hot',cal,bs,ctx)['net_pct']==out['net_pct']

def test_missing_context_is_not_zero_return_or_keep_holding():
 r={'day':'2025-01-02','code':'600001','entry_price':10}
 bs={r['day']:{'o':10,'c':10.1,'h':10.2,'l':9.9,'pc':10}}
 out=m.simulate(r,'hot',[r['day'],'2025-01-03'],bs,lambda _: {**context(),'core_strong':None})
 assert out['status']=='unknown_context' and 'net_pct' not in out

def test_two_day_confirmation_distinguishes_divergence_from_retreat():
 cal=['2025-01-02','2025-01-03','2025-01-06','2025-01-07','2025-01-08','2025-01-09']
 bs={d:{'o':10,'c':10,'h':10.1,'l':9.9,'pc':10} for d in cal}
 r={'day':cal[0],'code':'600001','entry_price':10}
 weak=lambda _: {**context(),'sector_count':1}
 first=m.simulate(r,'hot',cal,bs,weak)
 confirmed=m.simulate(r,'hot_confirm',cal,bs,weak)
 assert first['held']==1 and confirmed['held']==2
 assert confirmed['trace'][0]['state']=='observe'
 assert confirmed['trace'][1]['state']=='sector_cooling'
 def resets(d):return context() if d==cal[1] else weak(d)
 assert m.simulate(r,'hot_confirm',cal,bs,resets)['held']==4
