from app.services.monthly_research import monthly

def test_monthly_carries_nav_and_positions_across_months():
 r={'curve':[{'day':'2025-01-31','nav':110000,'positions':1},{'day':'2025-02-03','nav':99000,'positions':0}], 'trades':[{'exit':'2025-02-03','pnl':-1000}]}
 a,b=monthly(r)
 assert a['return_pct']==10 and a['open_positions']==1 and a['closed']==0
 assert b['return_pct']==-10 and b['drawdown_pct']==-10 and b['closed']==1
 assert abs((1+a['return_pct']/100)*(1+b['return_pct']/100)-.99)<1e-10

def test_no_trade_month_is_flat_not_a_win():
 r={'curve':[{'day':'2025-01-31','nav':100000,'positions':0}], 'trades':[]}
 m=monthly(r)[0]
 assert m['return_pct']==0 and m['win_rate'] is None
