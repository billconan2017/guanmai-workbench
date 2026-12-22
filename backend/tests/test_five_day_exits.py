from pathlib import Path
import importlib.util
p=Path(__file__).resolve().parents[2]/'scripts/study_five_day_exits.py'
spec=importlib.util.spec_from_file_location('five',p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def bar(o=10,h=10.7,l=9.3,c=10.1):return {'day':'2025-01-03','o':o,'h':h,'l':l,'c':c,'pc':10}
P={'hold':5,'target':3,'stop':5}

def test_daily_double_touch_is_stop_first_not_optimistic_high():
 a=m.evaluate(10,[bar()],P,'600001')
 assert a['reason']=='stop' and a['ambiguous'] and a['net_pct']==-5.4

def test_gap_below_stop_uses_worse_open():
 a=m.evaluate(10,[bar(o=9.2,h=9.3,l=9.1,c=9.25)],P,'600001')
 assert a['reason']=='gap_stop' and a['exit_price']==9.2 and a['net_pct']==-8.4

def test_open_above_target_does_not_claim_better_execution():
 a=m.evaluate(10,[bar(o=10.5,h=10.6,l=10.4,c=10.5)],P,'600001')
 assert a['exit_price']==10.3 and a['net_pct']==2.6

def test_fixed_close_and_blocked_not_zero():
 p={'hold':1,'target':None,'stop':None}
 assert m.evaluate(10,[bar()],p,'600001')['net_pct']==.6
 a=m.evaluate(10,[bar(o=9,h=9,l=9,c=9)],p,'600001')
 assert a['status']=='blocked_proxy' and 'net_pct' not in a

def test_single_price_rising_with_volume_is_not_automatically_blocked_for_sell():
 p={'hold':1,'target':None,'stop':None}
 b={**bar(o=11,h=11,l=11,c=11),'v':1000}
 assert m.evaluate(10,[b],p,'600001')['status']=='reference'
 assert m.evaluate(10,[{**b,'v':0}],p,'600001')['status']=='blocked_proxy'
 assert m.evaluate(10,[{**b,'o':9,'h':9,'l':9,'c':9}],p,'600001')['status']=='blocked_proxy'
