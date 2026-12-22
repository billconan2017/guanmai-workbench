from datetime import datetime
from app.services.readiness import assess
from app.services.data_evidence import SH

def ok(payload):return {'status':'ready','payload':payload}

def test_nonempty_wrong_date_limits_and_incomplete_minutes_never_ready():
 day='2026-09-16'
 ev={'limit_prices:000001':ok([{'t':'2026-09-14','h':11,'l':9}]),'minute_5:000001':ok([{'t':day+' 09:35:00','o':10,'h':11,'l':9,'c':10,'v':1,'sf':0}])}
 report=assess(day,ev,datetime(2026,9,17,10,tzinfo=SH));items={i['key']:i for i in report['items']}
 assert items['limits']['status']=='missing' and items['minute']['status']=='missing'
 assert '0/1' in items['limits']['value']

def test_minute_sample_and_actual_quote_time_not_fetch_time():
 day='2026-09-17';times=['09:35:00','09:40:00','09:45:00','09:50:00','09:55:00','10:00:00']
 ev={'basic_stock_list':ok([{'dm':'000001.SZ'}]),'minute_5:000001':ok([{'t':day+' '+t,'o':10,'h':11,'l':9,'c':10,'v':1,'sf':0} for t in times]),'market_snapshot_all':ok([{'dm':'000001','t':day+' 09:30:00','p':10,'o':9,'pc':1,'cje':100,'lb':1}])}
 report=assess(day,ev,datetime(2026,9,17,10,5,tzinfo=SH));items={i['key']:i for i in report['items']}
 assert items['minute']['status']=='ready'
 assert items['quote']['status']=='partial' and '过期' in items['quote']['detail']

def test_one_fresh_quote_cannot_hide_other_stale_quotes():
 day='2026-09-17';base={'p':10,'o':9,'pc':1,'cje':100,'lb':1}
 ev={'basic_stock_list':ok([{'dm':'000001'},{'dm':'000002'}]),'market_snapshot_all':ok([{**base,'dm':'000001','t':day+' 09:30:00'},{**base,'dm':'000002','t':day+' 10:05:00'}])}
 quote=next(i for i in assess(day,ev,datetime(2026,9,17,10,5,tzinfo=SH))['items'] if i['key']=='quote')
 assert quote['status']=='partial' and '1/2' in quote['detail']


def test_all_collection_routes_count_once_per_stock_and_accept_iso_time():
 day='2026-09-18'
 bars=[{'t':day+'T'+t+'+08:00','o':10,'h':11,'l':9,'c':10,'v':1,'sf':0} for t in ['09:35:00','09:40:00','09:45:00','09:50:00','09:55:00','10:00:00']]
 ev={'intraday_5:000993':ok(bars),'paper_live_minute:000993':ok(bars[:2]),'paper_live_limits:000993':ok([])}
 items={i['key']:i for i in assess(day,ev,datetime(2026,9,18,16,tzinfo=SH))['items']}
 assert items['minute']['value']=='1/1只早盘6根齐全'
 assert items['limits']['value']=='0/1只匹配所选日期'


def test_close_research_rejects_noon_quote_even_on_a_later_day():
 day='2026-09-18';base={'dm':'000001','p':10,'o':9,'pc':1,'yc':9.9,'cje':100,'lb':1}
 ev={'basic_stock_list':ok([{'dm':'000001'}]),'market_snapshot_all':ok([{**base,'t':day+' 12:59:59'}])}
 for now in [datetime(2026,9,18,16,tzinfo=SH),datetime(2026,9,21,10,tzinfo=SH)]:
  quote=next(i for i in assess(day,ev,now)['items'] if i['key']=='quote')
  assert quote['status']=='partial'
 ev['market_snapshot_all']=ok([{**base,'t':day+' 15:00:00'}])
 assert next(i for i in assess(day,ev,datetime(2026,9,18,16,tzinfo=SH))['items'] if i['key']=='quote')['status']=='ready'


def test_wrong_date_or_future_minute_bars_do_not_complete_coverage():
 day='2026-09-18'
 bars=[{'t':day+' '+t,'o':10,'h':11,'l':9,'c':10,'v':1,'sf':0} for t in ['09:35:00','09:40:00','09:45:00','09:50:00','09:55:00','10:00:00']]
 r=assess(day,{'intraday_5:000993':ok(bars)},datetime(2026,9,18,9,40,tzinfo=SH))
 assert next(i for i in r['items'] if i['key']=='minute')['status']=='missing'

def test_limits_can_be_cross_checked_by_youzi_market_daily_archive():
    """量脉涨跌停价缺当日行时，柚子全市场日K（同日归档）可交叉核验补齐；不认其它日期行。"""
    day='2026-12-15'
    ev={'limit_prices:603370':ok([{'t':'2026-12-14 15:00:00','h':36.58,'l':29.93}]),
        'limit_prices:603915':ok([]),
        'youzi_daily_kline':{'status':'ready','payload':{'rows':[
            {'code':'603370','date':day,'high_limit':36.58,'low_limit':29.93},
            {'code':'603915','date':day,'high_limit':19.36,'low_limit':15.84},
            {'code':'603999','date':'2026-12-14','high_limit':10.0,'low_limit':8.0}]}}}
    items={i['key']:i for i in assess(day,ev,datetime(2026,12,16,10,tzinfo=SH))['items']}
    assert items['limits']['status']=='ready'
    assert items['limits']['value']=='2/2只匹配所选日期'
    assert '2只由柚子全市场日K交叉核验补齐' in items['limits']['detail']

    # 柚子归档为另一日期时不得补；缺项仍照实报缺。
    ev['youzi_daily_kline']={'status':'ready','payload':{'rows':[
        {'code':'603915','date':'2026-12-14','high_limit':19.36,'low_limit':15.84}]}}
    items={i['key']:i for i in assess(day,ev,datetime(2026,12,16,10,tzinfo=SH))['items']}
    assert items['limits']['status']=='missing'
    assert '603370' in items['limits']['detail'] and '603915' in items['limits']['detail']
