from pathlib import Path
import importlib.util
p=Path(__file__).resolve().parents[2]/'scripts/expand_strategy_sample.py'
spec=importlib.util.spec_from_file_location('expanded',p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def test_sampling_is_deterministic_separate_by_board_without_outcome():
 rows=[{'day':'2025-01-02','code':str(i),'board':b,'future_gain':i} for i,b in enumerate(['主板']*10+['创业板']*10)]
 chosen=m.pick_stratified(rows,3)
 assert chosen==m.pick_stratified(list(reversed(rows)),3)
 assert len(chosen)==6 and sum(r['board']=='创业板' for r in chosen)==3

def test_completed_first_five_ignores_auction_and_future():
 bars=[{'time':f'09:{i:02d}','open':10,'close':11,'high':12,'low':9,'volume':100} for i in range(30,40)]
 result=m.first_five('2025-01-02',bars)
 assert result[0]['v']==500 and result[0]['t'].endswith('09:35:00')
 bars[0]['high']=1000;bars[-1]['high']=2000
 assert m.first_five('2025-01-02',bars)==result
 assert not m.first_five('2025-01-02',[b for b in bars if b['time']!='09:33'])

def test_fixed_holding_does_not_sell_at_intermediate_limit_and_board_threshold_differs():
 def bar(c,flat=False):return {'o':c,'c':c,'h':c if flat else c+1,'l':c if flat else c-1}
 bars={'2025-01-02':bar(10),'2025-01-03':bar(10),'2025-01-06':bar(9,True),'2025-01-07':bar(9.1)}
 future=['2025-01-03','2025-01-06','2025-01-07']
 assert m.daily_path(bars,'2025-01-02',future,1,'2025-01-07','600001')['status']=='blocked_proxy'
 assert m.daily_path(bars,'2025-01-02',future,2,'2025-01-07','600001')['status']=='reference'
 bars['2025-01-06']=bar(8.9)
 assert m.daily_path(bars,'2025-01-02',future,1,'2025-01-07','688001')['status']=='reference'
 assert m.daily_path(bars,'2025-01-02',future,1,'2025-01-07','600001')['status']=='blocked_proxy'
 assert m.daily_path(bars,'2025-01-02',future,5,'2025-01-07','600001')['status']=='pending'
