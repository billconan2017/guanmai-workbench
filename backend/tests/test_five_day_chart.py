from datetime import datetime
import pytest
from app.services import five_day_chart as chart

DAY='2026-12-08'
NOW=datetime(2026,12,8,15,1,tzinfo=chart.SH)

def bar(hm,price=10,volume=100):
    return dict(t=f'{DAY} {hm}:00',o=price,h=price,l=price,c=price,v=volume,
                a=price*volume*100,pc=9,sf=0)

def test_complete_grid_and_session_gap():
    assert len(chart.time_grid(1))==241 and len(chart.time_grid(5))==48
    assert chart.time_grid(1)[120:122]==['11:30','13:01']
    rows=[bar('09:30'),bar('09:31',11),bar('09:33',11),bar('11:31'),bar('13:00')]
    bars=chart.bars_by_day(rows,[DAY],1,NOW)[DAY]
    s=chart.session_rows(DAY,bars,1,NOW,9,'日线')
    assert [i['time'] for i in s['items']]==['09:30','09:31','09:33']
    assert s['volume_unit']=='手' and s['items'][1]['avg_price']==10.5
    assert s['items'][2]['avg_price'] is None and '09:32' in s['missing_times']
    assert s['items'][0]['pct']==11.1111

def test_unverified_units_and_baseline_conflict():
    wrong={**bar('09:30'),'v':10000}
    s=chart.session_rows(DAY,chart.bars_by_day([wrong],[DAY],1,NOW)[DAY],1,NOW,None,None)
    assert s['volume_unit'] is None and s['items'][0]['avg_price'] is None
    assert s['items'][0]['v'] is None and s['items'][0]['pct'] is None
    assert chart.baseline(DAY,'2026-12-07',9,{DAY:{'pc':10}},{})[0] is None
    assert chart.baseline(DAY,'2026-12-07',None,{'2026-12-07':{'c':9}},
                          {'09:31':{'pc':9}})==(None,None)

def test_sampled_counter_volume_is_shown_without_becoming_a_candle():
    # Only the row a difference was verified for carries lots; the session keeps
    # its average price empty because a sampled minute has no traded OHLCV.
    bars={hm:dict(t=f'{DAY} {hm}:00',time=hm,o=None,h=None,l=None,c=10,v=20,a=20000,
                  price_kind='sampled_quote',volume_basis='sampled_counter_lots',
                  source='market_snapshot_all') for hm in ('09:31','09:32')}
    s=chart.session_rows(DAY,bars,1,NOW,10,'快照昨收')
    assert [(i['time'],i['v'],i.get('volume_basis')) for i in s['items']]==[
        ('09:31',20,'sampled_counter_lots'),('09:32',20,'sampled_counter_lots')]
    assert all(i['avg_price'] is None for i in s['items'])
    assert s['volume_unit']=='手' and s['amount_unit']=='元'
    # A sampled row without a verified scale is still dropped, never guessed.
    plain={hm:{**bars[hm],'volume_basis':None} for hm in bars}
    assert all(i['v'] is None for i in chart.session_rows(DAY,plain,1,NOW,10,'快照昨收')['items'])

async def test_prefer_native_and_fall_back_per_day(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW
    async def cal():return ['2026-12-01','2026-12-02','2026-12-03','2026-12-04','2026-12-07',DAY]
    async def cached(code,days):return {},{}
    calls=[]
    async def fetch(api,code,interval,*args):
        calls.append((api,interval))
        return [bar('09:30'),bar('09:31')] if interval=='1' else [dict(t=DAY,pc=9)]
    async def fallback(code,days,now,deadline=None,existing=None,*,gateway_budget=False):
        bars={d:chart.bars_by_day([dict(bar('09:35'),t=d+' 09:35:00')],[d],5,now)[d] for d in days}
        return bars,{d:8.8 for d in days}
    async def save(*args):pass
    monkeypatch.setattr(chart,'datetime',Clock)
    monkeypatch.setattr(chart,'stored_calendar',cal)
    async def month(m):return {d:True for d in await cal() if d.startswith(m)}
    monkeypatch.setattr(chart,'exchange_month',month)
    monkeypatch.setattr(chart,'cached',cached)
    monkeypatch.setattr(chart,'request',fetch)
    async def no_local(code,days,now):return {d:{} for d in days},{}
    monkeypatch.setattr(chart,'stored_five',no_local)
    monkeypatch.setattr(chart,'fallback_days',fallback)
    monkeypatch.setattr(chart,'save_evidence',save)
    monkeypatch.setattr(chart,'_attempts',chart.OrderedDict())
    result=await chart.load_chart('600198',DAY)
    assert [d['interval'] for d in result['days']]==[5,5,5,5,1]
    assert result['anchor_close']==8.8 and result['days'][-1]['previous_close']==9
    assert ('kline_vip_history','1') in calls and ('kline_history','d') in calls


async def test_five_minute_fallback_fetches_multiple_days_in_one_request(monkeypatch):
    days=['2026-12-07',DAY]
    calls=[]
    async def local(code,day,now):return [],9,None
    async def fetch(api,code,interval,start,end,limit,ttl):
        calls.append((api,interval,start,end))
        return [dict(bar('09:35'),t=d+' 09:35:00') for d in days]
    async def save(*args):pass
    monkeypatch.setattr(chart,'local_series',local)
    monkeypatch.setattr(chart,'request',fetch)
    monkeypatch.setattr(chart,'save_evidence',save)
    result,bases=await chart.fallback_days('600198',days,NOW)
    assert len(calls)==1 and calls[0][:2]==('kline_history','5')
    assert all('09:35' in result[d] and bases[d]==9 for d in days)


async def test_single_closed_returns_no_bars(monkeypatch):
    async def local():return []
    async def month(m):return {'2026-10-01':False}
    monkeypatch.setattr(chart,'stored_calendar',local)
    monkeypatch.setattr(chart,'exchange_month',month)
    for day in ('2026-12-05','2026-10-01'):
        r=await chart.load_chart('600198',day,1)
        assert r['days']==[] and r['status']=='closed' and r['through_day'] is None


async def test_cross_year_five_uses_both_exchange_months(monkeypatch):
    calls=[]
    async def local():return ['2023-12-28','2023-12-29','2025-01-02']
    async def month(m):
        calls.append(m)
        return {d:True for d in {'2025-01':['2025-01-02'],'2024-12':['2024-12-25','2024-12-26',
                    '2024-12-27','2024-12-30','2024-12-31']}[m]}
    monkeypatch.setattr(chart,'stored_calendar',local)
    monkeypatch.setattr(chart,'exchange_month',month)
    state,days,prior,covered=await chart.chart_sessions('2025-01-02',5)
    assert state=='open' and covered and days==['2024-12-26','2024-12-27','2024-12-30','2024-12-31','2025-01-02']
    assert prior=='2024-12-25' and calls==['2025-01','2024-12']


async def test_unknown_never_jumps_to_disjoint_local_history(monkeypatch):
    async def local():return ['2023-12-29','2025-01-02']
    async def unavailable(month):return None
    monkeypatch.setattr(chart,'stored_calendar',local)
    monkeypatch.setattr(chart,'exchange_month',unavailable)
    r=await chart.load_chart('600198','2024-12-30',5)
    assert r['status']=='calendar_unknown' and r['days']==[]
    state,days,previous,complete=await chart.chart_sessions('2025-01-02',5)
    assert state=='open' and days==['2025-01-02'] and previous is None and not complete


def test_reject_partial_or_malformed_official_month():
    rows=[{'jyrq':f'2024-12-{i:02d}','jybz':'1' if i==2 else '0'} for i in range(1,32)]
    assert chart.exchange_flags(rows,'2024-12')['2024-12-02']
    assert chart.exchange_flags(rows[:-1],'2024-12') is None
    assert chart.exchange_flags(rows+[rows[2]],'2024-12') is None
    assert chart.exchange_flags([dict(rows[0],jybz='1'),*rows[1:]],'2024-12') is None


@pytest.mark.parametrize('code,expected_api,native_count,expected_interval',[
    ('920000','market_bj_kline',0,5),('600198','kline_history',2,5),
    ('600198','kline_history',241,1)])
async def test_choose_single_resolution_and_target_market(monkeypatch,code,expected_api,native_count,expected_interval):
    async def sessions(*args):return 'open',[DAY],'2026-12-07',True
    async def cached(*args):
        return {DAY:[bar(hm) for hm in chart.time_grid(1)[:native_count]]},{}
    async def native_cache(*args):return {}
    async def local_series(*args):return [],None,None
    async def save(*args):pass
    calls=[]
    async def request(api,full_code,interval,*args):
        calls.append((api,full_code,interval))
        if interval=='1':return []
        if interval=='5':return [bar(hm) for hm in chart.time_grid(5)]
        return [{'t':DAY,'pc':9.44}]
    monkeypatch.setattr(chart,'chart_sessions',sessions)
    monkeypatch.setattr(chart,'cached',cached)
    monkeypatch.setattr(chart,'native_cache',native_cache)
    monkeypatch.setattr(chart,'local_series',local_series)
    monkeypatch.setattr(chart,'save_evidence',save)
    monkeypatch.setattr(chart,'request',request)
    monkeypatch.setattr(chart,'_attempts',chart.OrderedDict())
    day=(await chart.load_chart(code,DAY,1))['days'][0]
    assert day['interval']==expected_interval and len(day['items'])==(48 if expected_interval==5 else 241)
    assert day['previous_close']==9.44
    if code=='920000':
        assert day['source']==expected_api
        assert set(calls)=={(expected_api,code+'.BJ','5'),(expected_api,code+'.BJ','d')}


async def test_busy_provider_keeps_cached_chart_and_readers_do_not_queue(monkeypatch):
    import asyncio
    started=asyncio.Event()
    calls=[]
    async def sessions(*args):return 'open',[DAY],'2026-12-07',True
    async def cache(*args):return {DAY:[bar('09:30'),bar('09:31')]},{DAY:9}
    async def five(*args):
        data=[bar(hm) for hm in chart.time_grid(5)]
        return chart.bars_by_day(data,[DAY],5,NOW),{DAY:9}
    async def slow(api,*args):
        calls.append(api)
        started.set()
        await asyncio.sleep(10)
    monkeypatch.setattr(chart,'chart_sessions',sessions)
    monkeypatch.setattr(chart,'cached',cache)
    monkeypatch.setattr(chart,'stored_five',five)
    monkeypatch.setattr(chart,'request',slow)
    monkeypatch.setattr(chart,'REMOTE_BUDGET',.2)
    monkeypatch.setattr(chart,'_attempts',chart.OrderedDict())
    task=asyncio.create_task(chart.load_chart('600198',DAY,1))
    await asyncio.wait_for(started.wait(),.1)
    second=await asyncio.wait_for(chart.load_chart('600198',DAY,1),.1)
    assert not task.done()
    first=await asyncio.wait_for(task,.4)
    assert first==second and len(first['days'][0]['items'])==48
    assert calls==['kline_vip_history']


@pytest.mark.parametrize('background, already_complete, expected_end, requests',[
    (False,False,'10:10',1),  # Display returns the existing true last point promptly.
    (True,False,'10:11',1),   # Collector can await the same slower response.
    (True,True,'10:11',0),    # Increasing the budget never requests a complete minute set.
])
async def test_warm_intraday_refresh_budget(monkeypatch,background,already_complete,expected_end,requests):
    import asyncio
    active=NOW.replace(hour=10,minute=11,second=12)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return active
    async def sessions(*args):return 'open',[DAY],'2026-12-07',True
    async def cached(*args):
        end='10:11' if already_complete else '10:10'
        return {DAY:[bar(t) for t in chart.time_grid(1) if t<=end]}, {DAY:9}
    calls=[]
    async def slow(api,code,interval,*args):
        calls.append((api,interval))
        await asyncio.sleep(.050)
        return [bar('10:11')]
    archives=[]
    async def save(key,day,reply):archives.append((key,day,reply['data'][-1]['time']))
    monkeypatch.setattr(chart,'datetime',Clock)
    monkeypatch.setattr(chart,'chart_sessions',sessions)
    monkeypatch.setattr(chart,'cached',cached)
    monkeypatch.setattr(chart,'request',slow)
    monkeypatch.setattr(chart,'save_evidence',save)
    monkeypatch.setattr(chart,'REMOTE_BUDGET',.025)
    monkeypatch.setattr(chart,'INTERACTIVE_WARM_BUDGET',.010)
    monkeypatch.setattr(chart,'_attempts',chart.OrderedDict())
    reply=await chart.load_chart('600198',DAY,1,background=background)
    assert reply['days'][0]['items'][-1]['time']==expected_end
    assert calls==[('kline_vip_history','1')]*requests
    assert archives==([('chart_intraday_1:600198',DAY,'10:11')] if background and requests else [])


async def test_simultaneous_distinct_symbols_reserve_their_own_refresh():
    from contextlib import AsyncExitStack
    async with AsyncExitStack() as stack:
        for index in range(33):
            assert await stack.enter_async_context(chart.refresh_slot(f'{index:06d}'))
        assert not await stack.enter_async_context(chart.refresh_slot('000000'))
    async with chart.refresh_slot('000000') as available:
        assert available


async def test_beijing_live_producer_archives_a_slow_native_five_minute_bar(monkeypatch):
    import asyncio
    active=NOW.replace(hour=10,minute=10)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return active
    async def sessions(*args):return 'open',[DAY],'2026-12-07',True
    async def cached(*args):return {},{DAY:9}
    async def five(*args):
        existing=[bar(t) for t in chart.time_grid(5) if t<'10:10']
        return chart.bars_by_day(existing,[DAY],5,active),{DAY:9}
    calls=[]
    async def pull(api,code,interval,*args):
        calls.append((api,code,interval))
        await asyncio.sleep(.05)
        return [bar('10:10')]
    saved=[]
    async def save(key,day,reply):saved.append((key,day,reply['data'][-1]['time']))
    monkeypatch.setattr(chart,'datetime',Clock)
    monkeypatch.setattr(chart,'chart_sessions',sessions)
    monkeypatch.setattr(chart,'cached',cached)
    monkeypatch.setattr(chart,'stored_five',five)
    monkeypatch.setattr(chart,'request',pull)
    monkeypatch.setattr(chart,'save_evidence',save)
    monkeypatch.setattr(chart,'REMOTE_BUDGET',.025)
    result=await chart.load_chart('920000',DAY,1,background=True)
    assert result['days'][0]['items'][-1]['time']=='10:10'
    assert calls==[('market_bj_kline','920000.BJ','5')]
    assert saved==[('chart_native_5:920000',DAY,'10:10')]
