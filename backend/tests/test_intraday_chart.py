from app.services.intraday_chart import chart_data as build_chart
from app.services.data_evidence import SH
from datetime import datetime

def chart_data(*args,**kwargs):
    return build_chart(*args,now=datetime(2026,9,17,15,10,tzinfo=SH),**kwargs)

def bar(time,**kw):
    return dict(t='2026-09-17 '+time,o=10,h=11,l=9,c=10.2,v=100,a=1020,pc=10,**kw)

def test_intraday_rejects_wrong_dates_and_invalid_bars_without_filling_gaps():
    good=bar('09:35:00')
    bad=dict(good,t='2026-09-16 09:40:00')
    invalid=dict(good,t='2026-09-17 09:40:00',c=12)
    r=chart_data('2026-09-17',[good,bad,invalid,bar('09:45:00'),bar('12:00:00')],previous_close=10)
    assert [x['time'] for x in r['items']]==['09:35','09:45']
    assert r['previous_close']==10

def test_inconsistent_previous_close_is_not_drawn():
    r=chart_data('2026-09-17',[bar('09:35:00'),dict(bar('09:40:00'),pc=9)])
    assert r['previous_close'] is None

def test_missing_volume_does_not_invent_vwap():
    r=chart_data('2026-09-17',[dict(bar('13:05:00'),v=None,a=None)])
    assert r['items'][0]['v'] is None and 'vwap' not in r['items'][0]


def test_future_bar_and_previous_bar_close_are_not_today_evidence():
    r=build_chart('2026-09-17',[bar('09:35:00'),bar('09:40:00')],now=datetime(2026,9,17,9,36,tzinfo=SH))
    assert len(r['items'])==1 and r['previous_close'] is None


def test_previous_close_uses_only_valid_same_session_quote():
    from app.services.intraday_chart import previous_close_for
    ev={'market_quote:001389':{'status':'ready','payload':[{'code':'001389','t':'2026-09-22 10:20:00','yc':185.93}]}}
    assert previous_close_for(ev,'001389','2026-09-22')==185.93
    assert previous_close_for(ev,'001389','2026-09-21') is None
    assert previous_close_for(ev,'002792','2026-09-22') is None
    ev['market_quote:001389']['payload'][0]['yc']='nan'
    assert previous_close_for(ev,'001389','2026-09-22') is None
    ev['market_snapshot_all']={'status':'ready','payload':[{'code':'001389','t':'2026-09-22','yc':185.93}]}
    assert previous_close_for(ev,'001389','2026-09-22')==185.93


def test_expected_times_excludes_open_auction_and_lunch():
    from app.services.intraday_chart import expected_times
    day='2026-09-17'
    for hour,minute,n,last in [(9,33,0,None),(9,35,1,'09:35'),(11,30,24,'11:30'),
                               (13,0,24,'11:30'),(13,5,25,'13:05'),(15,0,48,'15:00')]:
        seen=expected_times(day,datetime(2026,9,17,hour,minute,tzinfo=SH))
        assert len(seen)==n and (seen[-1] if seen else None)==last


async def test_gap_backfill_keeps_archived_bars_and_scopes_date_and_frequency(monkeypatch):
    from app.services import intraday_chart as charts,market_session,workbench as wb
    day='2026-09-17';now=datetime(2026,9,17,9,46,tzinfo=SH)
    code='600198';stored=chart_data(day,[bar('09:35:00')])['items']
    calls=[];writes=[]
    async def local(*args):return stored,10,None
    async def status(*args,**kwargs):return dict(state='open')
    async def call(api,params,ttl):
        calls.append((api,params));return dict(ok=True,data=[bar('09:40:00'),bar('09:45:00'),
                bar('09:50:00'),dict(bar('09:40:00'),t='2026-09-16 09:40:00')])
    async def save(key,date,resp):
        writes.append((key,date));stored[:]=resp['data']
    monkeypatch.setattr(charts,'local_series',local)
    monkeypatch.setattr(market_session,'status',status)
    monkeypatch.setattr(wb.liangmai,'call',call)
    monkeypatch.setattr(wb,'save_evidence',save)
    monkeypatch.setattr(charts,'_retry_at',charts.OrderedDict())
    preview=await charts.get_chart(code,day,now)
    assert preview['status']=='partial' and not calls
    res=await charts.get_chart(code,day,now,refresh=True)
    assert res['status']=='ready' and res['expected_count']==len(stored)==3
    assert [row['time'] for row in res['items']]==['09:35','09:40','09:45']
    assert res['interval']==5 and res['previous_close']==10
    await charts.get_chart(code,day,now)
    assert len(calls)==1 and calls[0][1]['et']=='20260917094500' and calls[0][1]['cq']=='n'
    assert writes==[('chart_intraday_5:'+code,day)]


async def test_no_data_keeps_partial_and_limits_retries(monkeypatch):
    from app.services import intraday_chart as charts,market_session,workbench as wb
    now=datetime(2026,9,17,10,3,tzinfo=SH);day='2026-09-17'
    async def status(*args,**kwargs):return {'state':'open'}
    async def local(*args):return chart_data(day,[bar('09:35:00')])['items'],None,None
    calls=[]
    async def fail(*args,**kw):calls.append(1);return dict(ok=False)
    monkeypatch.setattr(market_session,'status',status)
    monkeypatch.setattr(charts,'local_series',local)
    monkeypatch.setattr(wb.liangmai,'call',fail)
    monkeypatch.setattr(charts,'_retry_at',charts.OrderedDict())
    result=await charts.get_chart('600198',day,now,refresh=True)
    await charts.get_chart('600198',day,now,refresh=True)
    assert len(calls)==1 and result['status']=='partial' and len(result['items'])==1
    assert len(result['missing_times'])==5 and result['missing_times'][-1]=='10:00'


async def test_closed_day_never_calls_remote_or_local_series(monkeypatch):
    from app.services import intraday_chart as charts,market_session
    async def closed(*args,**kwargs):return dict(state='closed')
    async def forbidden(*args):raise AssertionError()
    monkeypatch.setattr(market_session,'status',closed)
    monkeypatch.setattr(charts,'local_series',forbidden)
    result=await charts.get_chart('600198','2026-09-13',datetime(2026,9,17,15,0,tzinfo=SH))
    assert result['status']=='closed' and result['items']==[] and result['expected_count']==0


async def test_recorded_quotes_remain_separate_from_five_minute_bars(monkeypatch):
    from app.services import intraday_chart as charts
    day='2026-09-17'
    async def bars(code,day,now,*,refresh):
        assert not refresh
        return {'items':[],'interval':5,'expected_count':0,'status':'pending'}
    async def auction(code,day,now):
        return [dict(time='09:21:03',price=10.11)]
    monkeypatch.setattr(charts,'get_chart',bars)
    monkeypatch.setattr(charts,'observed_quotes',auction)
    result=await charts.chart_with_observations('600198',day)
    assert result['items']==[] and result['observed_quotes']==[dict(time='09:21:03',price=10.11)]
    async def empty(code,day,now):return []
    monkeypatch.setattr(charts,'observed_quotes',empty)
    assert (await charts.chart_with_observations('600198',day))['observed_quotes']==[]


async def test_local_quote_query_is_ordered_and_bounded_by_observation_time():
    import os
    import pytest
    if os.environ.get('FUPAN_TEST_DB')!='1':
        pytest.skip('isolated database only')
    from sqlalchemy import text
    from app.database import engine
    from app.services.intraday_chart import observed_quotes
    try:
        async with engine.begin() as c:
            await c.execute(text("""INSERT INTO wb_quote_observations
                (code,quote_at,trade_date,observed_at,price,prev_close,pct,source) VALUES
                ('600196','2026-12-09 09:31:12+08','2026-12-09','2026-12-09 09:31:14+08',10.22,10,2.2,'test'),
                ('600196','2026-12-09 09:31:02+08','2026-12-09','2026-12-09 09:31:04+08',10.11,10,1.1,'test'),
                ('600196','2026-12-09 09:31:18+08','2026-12-09','2026-12-09 09:31:22+08',10.33,10,3.3,'test'),
                ('600196','2026-12-08 09:31:02+08','2026-12-08','2026-12-08 09:31:04+08',10.44,10,4.4,'test')
                """))
        now=datetime(2026,12,9,9,31,20,tzinfo=SH)
        assert await observed_quotes('600196','2026-12-09',now)==[
            {'time':'09:31:02','price':10.11},{'time':'09:31:12','price':10.22}]
        assert await observed_quotes('600196','2026-12-07',now)==[]
    finally:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_quote_observations WHERE source='test' AND code='600196'"))
        await engine.dispose()
