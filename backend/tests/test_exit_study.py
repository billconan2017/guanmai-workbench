from app.services.exit_study import evaluate_exit,money

DAY='2026-09-18';EXIT='2026-09-21'
def bar(t,o=10,h=10.1,l=9.9,c=10):return dict(t=t,o=o,h=h,l=l,c=c,v=100,sf=0,pc=10)
def minutes():
 return [bar(EXIT+f' {h:02}:{m:02}:00') for h in range(9,16) for m in range(0,60,5) if '09:35'<=f'{h:02}:{m:02}'<='11:30' or '13:05'<=f'{h:02}:{m:02}'<='15:00']
def run(ms,policy=None,asof=EXIT):return evaluate_exit(DAY,10,[DAY,EXIT],[bar(DAY),bar(EXIT)],ms,[],asof,policy or {'hold':1,'target':5,'stop':3})
def test_t1_no_same_day_sale_and_pending():
 ms=minutes();assert len(ms)==48
 r=run([bar(DAY+' 10:00:00',h=11)]+ms)
 assert r['exit_date']==EXIT and r['exit_price']==10
 assert run(ms,asof=DAY)['status']=='pending'
def test_same_bar_ambiguity_and_gap_loss_are_conservative():
 ms=minutes();ms[0]=bar(EXIT+' 09:35:00',h=10.6,l=9.6)
 r=run(ms);assert r['ambiguous'] and r['exit_price']==9.7 and r['optimistic_net_pct']>r['net_pct']
 ms[0]=bar(EXIT+' 09:35:00',o=9.2,h=9.4,l=9,c=9.3)
 assert run(ms)['exit_price']==9.2
 assert run(ms[:-1])['status']=='unknown'
def test_fees_round_lots_and_one_price_rejected():
 assert money(200,210) is None
 assert money(10,10)['net_pct']<0
 ms=minutes();ms[0]=bar(EXIT+' 09:35:00',o=11,h=11,l=11,c=11)
 assert run(ms)['status']=='blocked'

def test_early_target_does_not_wait_for_max_holding_window():
 ms=minutes();ms[0]=bar(EXIT+' 09:35:00',h=10.6)
 r=evaluate_exit(DAY,10,[DAY,EXIT,'2026-09-22'],[bar(DAY),bar(EXIT)],ms,[],EXIT,{'hold':2,'target':5,'stop':3})
 assert r['status']=='reference' and r['exit_date']==EXIT and r['exit_price']==10.5
