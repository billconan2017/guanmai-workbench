from app.services.market_panels import build_panel, qualified_source

DAY = '2026-12-08'


def source(api, payload):
    return qualified_source(api,payload,DAY,'2026-12-09T14:00:00+08:00')


def test_flow_filters_upstream_time_instead_of_assuming_retrieval_date_and_preserves_window():
    stock={'dm':'600001','mc':'实测','zljlr':800,'t':'2026-12-0716:12:01'}
    assert source('flow_main_inflow_rank',[stock]) is None
    batch=[dict(dm='S1',mc='板块甲',net3=-10,ac3=-.2,t=DAY+'15:39:57'),
           dict(dm='S2',mc='板块乙',net3=130,ac3=.4,t=DAY+'15:39:57')]
    result=build_panel('capital-flow',DAY,{'flow_sector_map':source('flow_sector_map',batch)},None)
    assert [r['rank'] for r in result['sectors']]==[1,2]
    assert result['sectors'][0]['window_days']==3 and result['sectors'][0]['net_inflow']==130
    assert result['stocks']==[] and result['status']=='partial' and result['gaps']


def test_lhb_does_not_sum_overlapping_disclosures_or_attribute_branch_totals_to_stock():
    common=dict(thsCode='301661',name='样本',endDate=DAY)
    rows=[{**common,'reason':'连续三个交易日内','buyAmount':1000000000,'sellAmount':0},
          {**common,'reason':'日涨幅','buyAmount':100000,'sellAmount':20000},
          {**common,'reason':'日换手率','buyAmount':100000,'sellAmount':20000}]
    daily=source('lhb_daily',rows)
    seats=source('lhb_trader_records',[dict(rq=DAY,gpdm='301661',yyb='乙营业部',sblx=1,mrje=5000,mcje=0)])
    branch=source('lhb_branch_stat',[dict(t=DAY,yybmc='甲营业部',totalb=100,totals=50,top3='样本')])
    panel=build_panel('lhb-daily',DAY,{'lhb_daily':daily,'lhb_branch_stat':branch,'lhb_trader_records':seats},None)
    stock,=panel['items']
    assert stock['net_amount']==80000 and len(stock['listings'])==3
    assert [r['name'] for r in stock['buy_seats']]==['乙营业部'] and stock['sell_seats']==[]
    assert panel['branches'][0]['buy_amount']==1000000
    assert panel['top_buy']==[stock] and panel['top_sell']==[] and panel['money_unit']=='元'


def test_auction_keeps_confirmed_zero_and_merges_both_rankings():
    empty={'todayList':[],'zt1Count':0,'zt2Count':0,'dtCount':0}
    assert source('auction_one_word_limit',empty)==empty
    assert qualified_source('auction_one_word_limit',empty,DAY,DAY+'T09:15:00+08:00') is None
    assert source('auction_one_word_limit',{'todayList':[]}) is None
    stock={'code':'000001','name':'样本','period':0,'time':DAY}
    p={'auction_morning_grab_amount':source('auction_morning_grab_amount',[{**stock,'type':1,'qcwtje':50}]),
       'auction_morning_grab_change':source('auction_morning_grab_change',[{**stock,'type':4,'qczf':4}] ),
       'auction_one_word_limit':empty}
    grabs=build_panel('auction-review',DAY,p,None)['grabs']
    assert len(grabs)==1 and (grabs[0]['rank_change'],grabs[0]['rank_amount'])==(1,1)
    assert grabs[0]['auction_change']==4 and grabs[0]['order_amount']==50


def test_emotion_selects_exact_day_and_preserves_missing_phase_cycle():
    series={'colNameList':['date1','szbl','dmqx'], 'contentList':[[20261207,42,8],[20261208,93.89,1]]}
    p={'anomaly_emotion_cycle':source('anomaly_emotion_cycle',series)}
    result=build_panel('mood-snapshot',DAY,p,None)
    assert result['emotion']['value']==93.89 and result['emotion']['cycle_no'] is None
    assert result['status']=='partial' and result['emotion']['phase'] is None

def test_single_day_lhb_statistics_are_scoped_by_row_date_and_exposed_in_yuan():
    # days=5 windows return one row per session; only the requested session counts.
    stat=[{'dm':'300324','mc':'旋极信息','count':2,'totalb':103343.97,'totals':65317.15,
           'netp':38026.82,'xb':8,'xs':5,'t':DAY},
          {'dm':'300324','mc':'旋极信息','count':1,'totalb':900.0,'totals':100.0,'netp':800.0,
           'xb':4,'xs':2,'t':'2026-12-07'}]
    track=[{'dm':'600895','mc':'张江高科','be':0,'bcount':0,'se':27790.2,'scount':1,'ende':0,'t':DAY}]
    detail=[{'dm':'688203','mc':'海正生材','t':DAY,'buy':17015.28,'sell':0,'type':0},
            {'dm':'300520','mc':'科大国创','t':'2026-12-05','buy':2717.77,'sell':5704.42,'type':0}]
    panel=build_panel('lhb-daily',DAY,{'lhb_stock_stat':source('lhb_stock_stat',stat),
                                       'lhb_institution_track':source('lhb_institution_track',track),
                                       'lhb_institution_detail':source('lhb_institution_detail',detail)},None)
    stock,=panel['stock_stats']
    assert stock['count']==2 and stock['net_amount']==380268200.0 and stock['buy_amount']==1033439700.0
    # netp is the supplier's own net for the same row; the panel must not re-derive it.
    assert stock['net_amount']==stock['buy_amount']-stock['sell_amount']
    institution,=panel['institutions']
    assert institution['sell_amount']==277902000.0 and institution['net_amount']==0
    # The detail table spans several sessions; only the requested day survives.
    entry,=panel['institution_detail']
    assert entry['code']=='688203' and entry['side']=='买入' and entry['buy_amount']==170152800.0
    assert panel['stat_window_days']==5 and panel['money_unit']=='元'


def test_institution_detail_side_follows_net_not_buy_presence():
    # 2026-12-11 audit: 27/100 sampled rows had a larger sell amount yet were
    # labelled 买入 because the old rule only checked buy>0.
    detail=[{'dm':'600001','mc':'卖压样本','t':DAY,'buy':100.0,'sell':500.0,'type':0},
            {'dm':'600002','mc':'买压样本','t':DAY,'buy':500.0,'sell':100.0,'type':0},
            {'dm':'600003','mc':'对倒样本','t':DAY,'buy':200.0,'sell':200.0,'type':0},
            {'dm':'600004','mc':'纯卖样本','t':DAY,'buy':0,'sell':300.0,'type':0}]
    panel=build_panel('lhb-daily',DAY,{'lhb_institution_detail':source('lhb_institution_detail',detail)},None)
    sides={r['code']:r['side'] for r in panel['institution_detail']}
    assert sides=={'600001':'卖出','600002':'买入','600003':'均衡','600004':'卖出'}
    # Both amounts stay visible so the reader can verify the direction.
    row=next(r for r in panel['institution_detail'] if r['code']=='600001')
    assert row['buy_amount']==1000000.0 and row['sell_amount']==5000000.0


def test_statistic_rows_of_another_session_are_rejected_not_zeroed():
    assert qualified_source('lhb_stock_stat',[{'dm':'000001','t':'2026-12-07'}],DAY,
                            '2026-12-09T14:00:00+08:00') is None
    assert qualified_source('lhb_institution_detail',[{'dm':'000001','t':'2026-12-07'}],DAY,
                            '2026-12-09T14:00:00+08:00') is None


def test_four_opening_and_four_closing_rankings_merge_into_one_row_per_stock():
    opens={api:source(api,[{'time':DAY,'period':0,'type':str(i+1),'code':'000001','name':'测试股份',
                            'qczf':2.5,'qccje':700,'qcwtje':900,'openAmt':1200}])
           for i,api in enumerate(('auction_morning_grab_amount','auction_morning_grab_turnover',
                                   'auction_morning_grab_open','auction_morning_grab_change'))}
    tails={api:source(api,[{'time':DAY,'period':1,'type':str(i+1),'code':'000001','name':'测试股份',
                            'qczf':1.1,'qccje':500,'qcwtje':600,'openAmt':800}])
           for i,api in enumerate(('auction_tail_grab_amount','auction_tail_grab_turnover',
                                   'auction_tail_grab_close','auction_tail_grab_change'))}
    panel=build_panel('auction-review',DAY,{**opens,**tails},None)
    grab,=panel['grabs']
    assert grab['rank_amount']==1 and grab['rank_turnover']==1 and grab['rank_open']==1 and grab['rank_change']==1
    assert grab['order_amount']==900 and grab['turnover']==700 and grab['open_amount']==1200
    # The close list keeps the supplier row order rather than inventing a sort key.
    close,=panel['tail_close']
    assert close['code']=='000001' and close['rank']==1 and close['auction_change']==1.1
    tail,=panel['tail_grabs']
    assert tail['tail_amount']==1 and tail['tail_change']==1 and tail['order_amount']==600


def test_tail_ranking_rows_follow_the_close_cross_period():
    # A period 0 row from the morning book must never be accepted as a tail board.
    assert qualified_source('auction_tail_grab_amount',
                            [{'time':DAY,'period':0,'type':'1','code':'000001'}],DAY,
                            '2026-12-08T16:00:00+08:00') is None
    assert qualified_source('auction_tail_grab_amount',
                            [{'time':DAY,'period':1,'type':'1','code':'000001'}],DAY,
                            '2026-12-08T16:00:00+08:00')
