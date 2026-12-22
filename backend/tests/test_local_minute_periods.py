from datetime import datetime
import pytest

from app.chart_feed import local_minutes as charts
from app.chart_feed.period_store import PeriodStore
from app.chart_feed.store import ParquetStore
from app.services.data_evidence import SH
from app.market_hours import time_grid

DAYS = ['2026-12-02','2026-12-03','2026-12-04','2026-12-07','2026-12-08']
DAY = DAYS[-1]
NOW = datetime(2026,12,9,10,24,tzinfo=SH)
CODE = '000555'
_real_window = charts.window


def row(day, hm, price=10):
    return dict(t=day+' '+hm+':00',o=price,h=price,l=price,c=price,v=100,a=price*10000,pc=price)


@pytest.fixture
def empty_archive(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    monkeypatch.setattr(charts.local_zip,'read_bars',lambda *_:[])
    async def calendar(day,size):
        return 'open', [d for d in DAYS if d<=day][-size:], None
    async def empty(*_):
        return []
    async def nearest(*_):
        return None
    async def bases(*_):
        return {}
    monkeypatch.setattr(charts,'_quote_bases',bases)
    monkeypatch.setattr(charts,'read_market_minutes',bases)
    monkeypatch.setattr(charts,'window',calendar)
    monkeypatch.setattr(charts,'_archive',empty)
    monkeypatch.setattr(charts,'_nearest',nearest)


async def test_promote_verified_cache_then_backfill_once_and_read_actual_partitions(empty_archive):
    bars = charts.minute.bars_by_day([row(d,m) for d in DAYS[:-1] for m in time_grid(1)],DAYS,1,NOW)
    cached = charts._five_body(CODE,DAY,'open',DAYS,None,bars,{},NOW)
    calls = []
    async def provider(api,params,ttl):
        calls.append((api,params))
        return dict(ok=True,data=[row(d,m,12) for d in DAYS for m in time_grid(1)])

    body = await charts.backfill_five(CODE,DAY,NOW,provider,cached_body=cached)
    assert body['status']=='ready' and body['gaps']['count']==0
    assert len(calls)==1 and calls[0][0]=='kline_vip_history'
    assert 'lt' not in calls[0][1] and calls[0][1]['st']=='20261202093000'
    store=ParquetStore()
    for d in DAYS:
        rows=store.read_frequency(CODE,d,'1m')
        assert len(rows)==241 and rows[-1]['time']==d+' 15:00:00'
        assert rows[0]['close']==(12 if d==DAY else 10)
    again=await charts.backfill_five(CODE,DAY,NOW,provider)
    assert again==body and len(calls)==1
    # The renderer never overwrites an existing true minute, even on a later request.
    different=charts._five_body(CODE,DAY,'open',DAYS,None,
        charts.minute.bars_by_day([row(DAYS[0],'09:30',20)],DAYS,1,NOW),{},NOW)
    await charts.backfill_five(CODE,DAY,NOW,provider,cached_body=different)
    assert store.read_frequency(CODE,DAYS[0],'1m')[0]['close']==10


async def test_upstream_failure_does_not_materialize_empty_shells(empty_archive):
    async def failed(*args,**kwargs):
        return dict(ok=False)
    with pytest.raises(RuntimeError,match='请求失败'):
        await charts.backfill_five(CODE,DAY,NOW,failed)
    assert not list(ParquetStore().root.rglob('*.parquet'))


async def test_native_hours_complete_groups_precise_gaps_and_unfinished_morning(empty_archive,monkeypatch):
    async def single(*args):
        return 'open',[DAY],None
    monkeypatch.setattr(charts,'window',single)
    missing='10:45'
    async def local_archive(code,days,interval):
        if not days:
            return []
        if interval==60:
            return [row(DAY,'10:30',11)]
        return [row(DAY,t) for t in time_grid(5) if t!=missing]
    monkeypatch.setattr(charts,'_archive',local_archive)
    body=await charts.local_bars_panel(CODE,DAY,'1h',NOW)
    assert [r['source'] for r in body['items']]==['量脉原生60分钟','12根5分钟线合成','12根5分钟线合成']
    assert body['items'][0]['o']==11
    assert body['gaps']==dict(missing_days=[DAY],missing_times=[DAY+' '+missing+':00'],count=1)
    forming=await charts.local_bars_panel(CODE,DAY,'1h',datetime(2026,12,8,10,10,tzinfo=SH))
    assert forming['forming'] and forming['forming']['complete'] is False and forming['gaps']['count']==0

    native=charts.hour.read_bars([row(DAY,'11:30',13)],[DAY],60,NOW)
    PeriodStore().write(CODE,'1h',DAY,
        dict(code=CODE,interval=60,adjustment='n',items=list(native.values())),source='upstream',source_api='kline_history')
    body=await charts.local_bars_panel(CODE,DAY,'4h',NOW)
    assert body['gaps']['count']==0 and body['items'][0]['source']=='2根原生60分钟＋2根由完整5分钟线合成的小时线'


async def test_nearest_actual_session_retains_requested_gaps(empty_archive,monkeypatch):
    old_days=['2026-11-24','2026-11-25','2026-11-26','2026-11-27','2026-11-30']
    async def calendar(day,size):
        return 'open',old_days if day=='2026-11-30' else DAYS,None
    monkeypatch.setattr(charts,'window',calendar)
    async def old(code,before,interval):
        return '2026-11-30'
    async def stored(code,days,interval):
        return [row('2026-11-30','09:30')] if '2026-11-30' in days else []
    monkeypatch.setattr(charts,'_nearest',old)
    monkeypatch.setattr(charts,'_archive',stored)
    body=await charts.local_five(CODE,DAY,NOW)
    assert body['day']==DAY and body['status']=='partial' and body['through_day']=='2026-11-30'
    assert [s['day'] for s in body['days']]==old_days
    assert body['days'][-1]['items'][0]['t'].startswith('2026-11-30')
    # 每天 1m 期望 240 根（09:30 集合竞价分钟可缺，不计缺口）：5 天 1200
    assert body['gaps']['missing_days']==DAYS and body['gaps']['count']==1200


async def test_closed_anchor_and_formation_cutoff(monkeypatch,empty_archive):
    async def cal():
        return tuple(DAYS)
    monkeypatch.setattr(charts,'local_calendar',cal)
    monkeypatch.setattr(charts,'_known_years',{2026})
    monkeypatch.setattr(charts,'window',_real_window)
    state, days, _ = await charts.window('2026-12-06',5)
    assert state=='closed' and days==DAYS[:3]
    async def archive(code,days,interval):
        return [row(d,m) for d in days for m in time_grid(1)]
    monkeypatch.setattr(charts,'_archive',archive)
    for hour_,minute_,n in [(9,29,0),(10,0,31),(12,0,121),(13,0,121),(13,1,122),(15,1,241)]:
        now=datetime(2026,12,8,hour_,minute_,tzinfo=SH)
        b=await charts.local_five(CODE,DAY,now)
        assert len(b['days'][-1]['items'])==n
        assert b['gaps']['count']==0

async def test_original_zip_native_sources_and_five_gaps(empty_archive,monkeypatch):
    async def one(*args):
        return 'open',[DAY],None
    monkeypatch.setattr(charts,'window',one)
    def local_zip(code,days,interval):
        if interval==60:
            return [row(d,t,13) for d in days for t in charts.hour.SIXTY]
        return [row(d,t) for d in days for t in time_grid(interval)]
    monkeypatch.setattr(charts.local_zip,'read_bars',local_zip)
    five=await charts.local_five(CODE,DAY,NOW)
    assert five['status']=='ready' and five['days'][0]['source']=='local_unadjusted_zip'
    assert all(r['source']=='local_unadjusted_zip' for r in five['days'][0]['items'])
    for period, label in [('5m','本地归档原生5分钟'),('1h','本地归档原生60分钟'),('4h','4根本地归档原生60分钟合成')]:
        body=await charts.local_bars_panel(CODE,DAY,period,NOW)
        assert body['status']=='ready' and not body['gaps']['count']
        assert all(r['source']==label for r in body['items'])

async def test_historical_window_uses_explicit_exchange_calendar(monkeypatch,tmp_path):
    from datetime import date,timedelta
    calendar=tmp_path/'交易日历.csv'
    dates=[date(2020,1,1)+timedelta(days=i) for i in range(366)]
    sessions={d.isoformat() for d in dates if d.weekday()<5 and d.isoformat()!='2020-11-19'}
    calendar.write_text('交易所,日期,是否交易,上一个交易日\n' +
        ''.join(f"SSE,{d},{'交易' if d.isoformat() in sessions else '休市'},\n" for d in dates),encoding='utf-8-sig')
    monkeypatch.setenv('GUANMAI_TRADE_CALENDAR_CSV',str(calendar))
    monkeypatch.setattr(charts,'_calendar',(0,()))
    monkeypatch.setattr(charts,'_known_years',frozenset())
    async def pg():
        return ['2025-03-03','2026-11-23']
    monkeypatch.setattr(charts,'stored_calendar',pg)
    state,days,_=await charts.window('2020-11-23',5)
    assert state=='open' and days==['2020-11-16','2020-11-17','2020-11-18','2020-11-20','2020-11-23']
    assert (await charts.window('2020-11-19',5))[0]=='closed'
    assert await charts.window('2022-06-06',5)==('unknown',[],None)
    assert await charts.window('2025-03-03',5)==('open',['2025-03-03'],None)


async def test_live_five_wire_window_is_stable_and_future_bars_never_land(empty_archive,monkeypatch):
    async def single(*_):
        return 'open',[DAY],None
    monkeypatch.setattr(charts,'window',single)
    keys=[]
    async def raw(_,params,ttl):
        keys.append(dict(params))
        return dict(ok=True,data=[row(DAY,'09:30'),row(DAY,'09:35'),row(DAY,'15:00')])
    for minute in (32,33):
        result=await charts.backfill_five(CODE,DAY,datetime(2026,12,8,9,minute,tzinfo=SH),raw)
        assert [x['time'] for x in result['days'][0]['items']]==['09:30']
    assert keys[0]==keys[1] and keys[0]['et']=='20261208150000'
    assert len(ParquetStore().read_frequency(CODE,DAY,'1m'))==1


async def test_five_http_reads_full_or_sparse_native_partitions_with_vendor_offline(empty_archive,monkeypatch):
    import httpx
    from fastapi import FastAPI
    from app.routers.workbench import router
    from app.chart_feed import period_cache
    from app.chart_feed.models import BarBatch
    offline=object()  # No transport or provider methods in this process.
    cache=period_cache.PeriodCache(gateway=offline,clock=lambda:NOW)
    monkeypatch.setattr(period_cache,'resolve_period',cache.resolve)
    app=FastAPI()
    app.include_router(router)
    store=ParquetStore()
    def seed(d):
        rows=[dict(code=CODE,date=d,frequency='1m',source='kline_vip_history',time=d+' '+hm+':00',
                   previous_close=9,open=10,high=10,low=10,close=10,volume_lots=1,amount_yuan=1000)
              for hm in time_grid(1)]
        store.upsert(BarBatch(CODE,'1m',rows,dict(observed_at=NOW.isoformat())))
    seed(DAYS[2])
    key=(CODE,DAY,'five','n')
    cache._error(key,'上游离线')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as client:
        url='/api/workbench/chart-period/'+CODE
        args=dict(day=DAY,period='five')
        partial=await client.get(url,params=args)
        body=partial.json()
        assert partial.status_code==200 and body['status']=='partial' and body['available_from']==DAYS[2]
        assert body['cache']['bars']==241 and body['gaps']['missing_days']==[d for d in DAYS if d!=DAYS[2]]
        assert int(partial.headers['X-Data-Gaps'])==4*240
        for d in DAYS:
            if d!=DAYS[2]:
                seed(d)
        ready=(await client.get(url,params=args)).json()
        assert ready['status']=='ready' and ready['cache']['bars']==5*241 and ready['available_from']==DAYS[0]
        assert ready['requested_days']==DAYS and ready['cache']['source']=='local'
        assert cache.upstream_calls==0 and not cache.tasks
    await cache.close()


async def test_five_uses_real_five_minute_reference_if_no_native_minutes(empty_archive,monkeypatch):
    async def stored(code,days,frequency):
        return [row(DAY,'09:35',12)] if frequency==5 and DAY in days else []
    monkeypatch.setattr(charts,'_archive',stored)
    result=await charts.local_five(CODE,DAY,NOW)
    assert result['status']=='partial' and result['available_from']==DAY and result['requested_days']==DAYS
    assert result['display_history']['display_only'] and result['gaps']['count']==5*240
    assert result['days'][-1]['interval']==5 and result['days'][-1]['items'][0]['c']==12
