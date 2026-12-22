from datetime import datetime, timedelta

import pytest

from app.chart_feed import period_sources as charts
from app.services.data_evidence import SH

DAY = '2026-12-08'
DAYS = ['2026-12-02','2026-12-03','2026-12-04','2026-12-07',DAY]
NOW = datetime(2026,12,8,15,1,tzinfo=SH)


def bar(day, hm, price=10):
    return dict(t=f'{day} {hm}:00',o=price,h=price,l=price,c=price,pc=9,
                v=100, a=price*10000, sf=0)


async def five_sessions(*args):
    return 'open', DAYS, '2026-12-01', True


@pytest.mark.parametrize('now,uses_live', [(NOW,True), (NOW+timedelta(days=1),False)])
async def test_five_uses_hourly_packages_and_at_most_one_local_live_point(monkeypatch,now,uses_live):
    calls=[]
    async def fetch(api,params,ttl):
        calls.append((api,params))
        return dict(ok=True, data=[bar(d,'09:30') for d in DAYS])
    async def spot(*args):return {d:9 for d in DAYS}
    def local(code,days,frequency):
        assert uses_live and days==[DAY] and frequency=='1m'
        return [bar(DAY,'09:30',12),bar(DAY,'09:31',13),bar(DAY,'09:32',14)],{DAY:9}
    monkeypatch.setattr(charts.minutes,'chart_sessions',five_sessions)
    monkeypatch.setattr(charts,'previous_closes',spot)
    monkeypatch.setattr(charts,'local_bars',local)
    body,api,supplemented=await charts.minute_panel('000555',DAY,5,now,fetch)
    assert len(calls)==20 and all(p['lt']==60 and name==api=='kline_vip_history' for name,p in calls)
    assert calls[0][1]['st']=='20261202093000' and calls[-1][1]['et']=='20261208150000'
    assert supplemented==DAYS and [len(s['items']) for s in body['days']]==[1,1,1,1,2 if uses_live else 1]
    assert body['days'][-1]['items'][0]['c']==10
    if uses_live:assert body['days'][-1]['items'][-1]['c']==14
    assert body['status']=='partial' and charts.gap_days(body)==DAYS


@pytest.mark.parametrize('period',['1h','4h'])
async def test_hours_preserve_native_and_aggregate_only_complete_blocks(monkeypatch,period):
    async def one_day(*args):return 'open',[DAY],None,True
    native=charts.hours.read_bars([bar(DAY,'10:30',31)],[DAY],60,NOW)
    async def cached(days,code,interval,end):return dict(native)
    async def fetch(api,params,ttl):
        assert params['interval']=='60'
        return {'ok':True,'data':[bar(DAY,'10:30',70),bar(DAY,'11:30',27)]}
    rows=[bar(DAY,t) for t in charts.hours.FIVE if t!='13:10']
    fives=charts.hours.read_bars(rows,[DAY],5,NOW)
    async def base(code,anchor,kind='5m'):
        if kind=='1h':
            return (await charts.bars_panel(code,anchor,'1h',NOW,fetch,base))[0]
        return {'items':list(fives.values())}
    monkeypatch.setattr(charts.minutes,'chart_sessions',one_day)
    monkeypatch.setattr(charts.hours,'cached',cached)
    body,_,_=await charts.bars_panel('000555',DAY,period,NOW,fetch,base)
    assert body['gaps']['missing_times']==[DAY+' 13:10:00']
    if period=='1h':
        assert body['status']=='partial' and body['missing_times']==[DAY+' 14:00:00']
        assert [(b['c'],b['source']) for b in body['items']]==[(31,'量脉原生60分钟'),(27,'量脉原生60分钟'),(10,'12根5分钟线合成')]
    else:
        assert body['status']=='missing' and body['missing_times']==[DAY+' 15:00:00']
        fives.update(charts.hours.read_bars([bar(DAY,'13:10')],[DAY],5,NOW))
        repaired,_,_=await charts.bars_panel('000555',DAY,period,NOW,fetch,base)
        assert repaired['status']=='ready' and repaired['items'][0]['source']=='2根原生60分钟＋2根由完整5分钟线合成的小时线'


async def test_week_preserves_verified_native_and_separates_data_gaps(monkeypatch):
    sessions=['2026-11-30','2026-12-01','2026-12-02','2026-12-03','2026-12-04','2026-12-07',DAY]
    daily=[dict(t=d,o=10,h=11,l=9,c=10,pc=9,v=100,a=100000) for d in sessions]
    async def calendar():return sessions
    def local(*_):return {'items':daily}
    calls=[]
    async def up(api,p,ttl):
        calls.append(p['interval'])
        return {'ok':True,'data':[dict(daily[4],v=500,a=500000)]}
    monkeypatch.setattr(charts,'stored_calendar',calendar)
    monkeypatch.setattr(charts.daily_warehouse,'read_series',local)
    body,_,_=await charts.calendar_panel('000555',DAY,'week','latest',NOW,up)
    assert calls==['w'] and body['native_verified']==1 and body['source_kind']=='native_checked'
    assert body['items'][0]['source']=='native' and body['items'][1]['source']=='daily'
    assert charts.gap_days(body)==[]


async def test_hour_with_all_native_bars_never_asks_for_fives(monkeypatch):
    async def calendar(*args):return 'open',[DAY],None,True
    async def cached(days,code,interval,end):
        return charts.hours.read_bars([bar(DAY,hm) for hm in charts.hours.SIXTY],days,60,end)
    async def unexpected(*args):pytest.fail('complete native archive must not trigger a fetch')
    monkeypatch.setattr(charts.minutes,'chart_sessions',calendar)
    monkeypatch.setattr(charts.hours,'cached',cached)
    async def hour(code,day,kind):
        assert kind=='1h'
        return (await charts.bars_panel(code,day,'1h',NOW,unexpected,unexpected))[0]
    body,_,_=await charts.bars_panel('000555',DAY,'4h',NOW,unexpected,hour)
    assert len(body['items'])==1 and body['items'][0]['source']=='4根量脉原生60分钟合成'


@pytest.mark.parametrize('absent', [False, True])
async def test_four_hour_uses_only_completed_hours_even_if_next_hour_has_a_gap(monkeypatch,absent):
    now = NOW.replace(hour=10,minute=40)
    native = charts.hours.read_bars([bar(DAY,'10:30',14)],[DAY],60,now)
    raw = [bar(DAY,'10:35',16)] if absent else [bar(DAY,'10:35',16),bar(DAY,'10:40',17)]
    fives = charts.hours.read_bars(raw,[DAY],5,now)
    hourly = dict(code='000555',trade_days=[DAY],cutoff=now.isoformat(),interval=60,adjustment='n',note='test',
                  **charts.hours.build([DAY],60,now,fives,native))
    body = charts.day_from_hours(hourly)
    assert body['items']==[]
    forming = body['forming']
    assert forming['complete'] is False and forming['asof']==DAY+' 10:30:00'
    assert forming['o']==forming['c']==14 and forming['v']==100 and forming['completed_hours']==1
    assert forming['input_times']==[DAY+' 10:30:00']
    assert body['forming_missing_times']==([DAY+' 10:40:00'] if absent else [])


async def test_noncontiguous_5m_backfill_covers_entire_requested_range(monkeypatch):
    async def calendar(*args):return 'open',DAYS,None,True
    def store(*args):return [],{}
    rows=[bar(d,hm) for d in DAYS for hm in charts.hours.FIVE]
    async def archived(*args):
        return charts.hours.read_bars([r for r in rows if r['t'][:10] in DAYS[1:-1]],DAYS,5,NOW)
    async def pull(api,p,ttl):
        assert p['lt']==240 and p['interval']=='5'
        return {'ok':True,'data':rows[-p['lt']:]}
    monkeypatch.setattr(charts.minutes,'chart_sessions',calendar)
    monkeypatch.setattr(charts,'local_bars',store)
    monkeypatch.setattr(charts.hours,'cached',archived)
    body,_,added = await charts.bars_panel('000555',DAY,'5m',NOW,pull,None)
    assert len(body['items'])==240 and not body['missing_times'] and added==[DAYS[0],DAYS[-1]]


def test_calendar_native_mismatch_is_scoped_and_future_native_is_never_used():
    sessions=['2026-11-23','2026-11-24','2026-11-25','2026-11-26','2026-11-27',
              '2026-11-30','2026-12-01','2026-12-02','2026-12-03','2026-12-04','2026-12-07',DAY]
    daily=[dict(t=d,o=10,h=11,l=9,c=10,pc=9,v=100,a=100000) for d in sessions]
    native=[dict(daily[4],t='2026-11-29',h=13,v=500,a=500000),
            dict(daily[9],t='2026-12-06',v=500,a=500000),
            dict(daily[-1],t='2026-12-13',c=99,h=99)]
    bars,verified,differences=charts.calendar_bars(daily,native,'week',DAY,sessions)
    assert (verified,differences)==(1,1)
    assert [b['source'] for b in bars]==['native','native','daily']
    assert bars[0]['h']==13 and bars[2]['c']==10 and bars[2]['partial']


def test_native_period_without_daily_bars_retains_price_but_no_invented_session_count():
    native=[dict(t='2026-11-29',o=9,h=10,l=8,c=10,pc=9,v=400,a=400000)]
    bars,verified,differences=charts.calendar_bars([],native,'week',DAY,[])
    assert bars[0]['source']=='native' and bars[0]['t']=='2026-11-29'
    assert bars[0]['sessions'] is None and bars[0]['first_trade_date'] is None
    assert (verified,differences)==(0,0)
