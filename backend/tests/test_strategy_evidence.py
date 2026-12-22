from app.services.strategy_evidence import metrics,assess

def trade(code='000001',values=(2,-1,3),state='simulated'):
    return {'signal_date':'2026-09-01','code':code,'entry_status':state,'paths':[{'hold':h,'status':'evaluated','net_pct':v,'exit_date':f'2026-09-0{h+1}'} for h,v in enumerate(values,1)]}

def test_high_win_rate_can_have_negative_expectancy():
    r=metrics([1]*9+[-20])
    assert r['win_rate']==90 and r['mean_net_pct']<0 and r['profit_factor']<1
    assert r['portfolio_drawdown'] is None

def test_same_cohort_and_t1_are_mandatory():
    good=trade();missing=trade('000002');missing['paths'][2]['status']='pending'
    invalid=trade('000003');invalid['paths'][0]['exit_date']='2026-09-01'
    r=assess({'trades':[good,good,missing,invalid],'complete':True},'test','historical')
    assert r['common_count']==1 and all(h['count']==1 for h in r['holds'])
    assert r['excluded']=={'duplicate':1,'unresolved_exit':1,'invalid_t1':1}
    assert not r['automatic_activation'] and r['state']=='collecting'

def test_no_losers_is_not_infinite_profit_factor():
    r=metrics([1,2,3]);assert r['profit_factor'] is None and r['payoff_ratio'] is None
    assert 0<r['win_interval'][0]<100
    assert metrics([])['win_rate'] is None

def test_missing_and_non_finite_not_counted_as_zero():
    r=trade();r['paths'][0]['net_pct']=float('nan')
    a=assess({'complete':True,'trades':[r,trade('000002',state='unknown')]},'test','prospective')
    assert a['common_count']==0 and a['holds'][0]['mean_net_pct'] is None

def test_recent_reconstruction_is_separate_and_common_cohort_is_preserved():
    from app.services.strategy_evidence import recent_reconstructions
    a=trade();b=trade('000002');b['paths'][2]['status']='blocked'
    for r in (a,b):r['execution_origin']='eod_reconstruction'
    rows=[{'strategy':'hot_auction_v1','trade_date':t['signal_date'],'code':t['code'],'result':t,'evaluated_at':'2026-09-04'} for t in (a,b)]
    rows.append({**rows[0],'code':'000003','result':{**a,'execution_origin':'prospective_confirmed'}})
    r=next(x for x in recent_reconstructions(rows) if x['name'].startswith('前日热点'))
    assert r['origin']=='reconstructed' and r['candidates']==2
    assert r['common_count']==1
    assert r['holds'][0]['individual_metrics']['count']==2
    assert r['holds'][2]['individual_count']==1
    assert not r['automatic_activation']
