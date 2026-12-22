import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
import sqlite3

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from test_datahub import hub, postgres  # reusable disposable database fixtures

from app.chart_feed import local_daily, local_minutes, local_trend, market_minutes as market
from app.chart_feed.liangmai_mapping import normalize_liangmai_session
from app.chart_feed.reader import LocalSnapshots, stream_event
from app.chart_feed.store import ParquetStore
from app.datahub.service import IncompleteHistory
from app.market_hours import time_grid
from app.services.data_evidence import SH
from app.services.history_repair import tick_schema
from app.services.market_minute_archive import archive_path, archive_schema

CODE = '600198'
DAY = '2026-12-08'
NOW = datetime(2026,12,9,15,35,tzinfo=SH)


def stamp(t):
    return datetime.fromisoformat(DAY+' '+t).replace(tzinfo=SH)


def quote(t='09:32:16',price=12):
    at=stamp(t)
    return dict(code=CODE,trade_date=date.fromisoformat(DAY),minute=at.replace(second=0),
                price=Decimal(price),amount=Decimal(300000),prev_close=Decimal(10),quality='ok',
                source_at=at,observed_at=at+timedelta(seconds=1))


def tick(t,price=15,**fields):
    at=stamp(t)
    return dict(code=CODE,trade_date=at.date(),minute=at.replace(second=0),
                open=price,high=price,low=price,close=price,volume_native=100.,
                amount_yuan=price*100,volume_shares=100.,source_at=at,observed_at=NOW,
                **{'quality':'verified','order_exact':True,**fields})


_sql_minutes = market._recent


async def empty(*args):
    return {}


@pytest.fixture
def local(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path/'minutes_market'))
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    monkeypatch.setattr(market,'_recent',empty)
    # The live branch also reads PG observations/calibrations; without
    # isolation a real nightly job's rollback on the shared engine surfaces
    # as RuntimeError (not SQLAlchemyError) and fails this synthetic test.
    async def no_rows(*args):
        return []
    monkeypatch.setattr(market,'_viewed',no_rows)
    async def no_calibrations(codes,day,asof):
        return {c:[] for c in codes}
    monkeypatch.setattr(market.quote_calibrate,'read_minutes',no_calibrations)
    async def no_fills(*_):
        return []
    monkeypatch.setattr(market,'_backfill',no_fills)
    monkeypatch.setattr(local_minutes,'_archive',empty)
    monkeypatch.setattr(local_minutes.local_zip,'read_bars',lambda *_:[])
    monkeypatch.setattr(local_minutes,'_quote_bases',empty)
    async def calendar(*_):
        return 'open',[DAY],None
    monkeypatch.setattr(local_minutes,'window',calendar)
    return tmp_path


async def test_real_market_archives_render_samples_without_invented_volume_or_ohlc(local):
    path = archive_path(date.fromisoformat(DAY))
    path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([quote(),quote('09:33:16',13),dict(quote('09:35:16'),code='000555')],
                                       schema=archive_schema()),path)
    ticks = path.parent.parent/'ticks'/DAY/'minute.parquet'
    ticks.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([tick('09:32:14',19),tick('09:33:14',17,order_exact=False),
                                         tick('13:00:03',18,quality='unverified'),
                                         tick('14:59:45',19),tick('15:00:00',20)],schema=tick_schema()),ticks)
    by_day = await market.read_market_minutes(CODE,[DAY],NOW)
    rows = by_day[DAY]
    assert set(rows)=={'09:32','09:33','13:01','15:00'}
    sample = rows['09:32']
    assert sample['price_kind']=='sampled_quote' and sample['cumulative_amount_yuan']==300000
    assert all(sample[k] is None for k in ('open','high','low','amount_yuan','volume_lots','avg_price'))
    assert rows['09:33']['close']==19 and rows['09:33']['volume_lots']==1 and rows['09:33']['previous_close']==10
    assert rows['13:01']['amount_yuan'] is None and rows['13:01']['quality']=='unverified'
    assert [rows['15:00'][k] for k in ('open','close','volume_lots','amount_yuan')]==[19,20,2,3900]
    earlier = (await market.read_market_minutes(CODE,[DAY],stamp('09:32:16'))).get(DAY,{})
    assert earlier=={}  # earlier than the actual receipt of every row
    trend = await local_trend.local_trend(CODE,DAY)
    five = await local_minutes.local_five(CODE,DAY,NOW)
    assert [x['c'] for x in trend['days'][0]['items']]==[x['c'] for x in five['days'][0]['items']]==[12,19,18,20]
    # 09:30 是集合竞价分钟，只缺它不算缺口（1m 口径），故 241-4-1=236
    assert trend['gaps']['count']==five['gaps']['count']==236
    assert five['days'][0]['items'][0]['v'] is None and five['days'][0]['items'][0]['pct']==20
    assert not list(ParquetStore().root.rglob('*.parquet'))  # display quotes never enter native OHLCV storage


async def test_native_bars_win_and_sse_observes_real_source_revision(local,monkeypatch):
    rows = [quote()]
    async def recent(*args):
        return list(rows)
    monkeypatch.setattr(market,'_recent',recent)
    store = ParquetStore()
    native = normalize_liangmai_session(CODE,DAY,{'days':[dict(day=DAY,source='kline_vip_history',
        interval=1,volume_unit='手',amount_unit='元',previous_close=10,
        items=[dict(time='09:32',o=11,h=11,l=11,c=11,v=1,a=1100)])]},now=NOW)
    store.upsert(native)
    async def status(*args):
        return {'status':'pending'}
    reader = LocalSnapshots(store,status,probe_seconds=0,market_reader=market.read_market_minutes)
    before = await reader.read(CODE,DAY)
    assert before['rows'][0]['source']=='kline_vip_history' and before['rows'][0]['close']==11
    rows.append(quote('09:33:12',13))
    second = await reader.read(CODE,DAY)
    event,patch=stream_event(before,second)
    assert event=='bars' and len(patch['rows'])==1
    assert patch['rows'][0]['price_kind']=='sampled_quote' and patch['rows'][0]['volume_lots'] is None
    assert second['collection']['source_time']==stamp('09:33:12').isoformat()
    assert second['rows'][0]['open']==11 and second['quality']['missing_times'][0]=='09:30'
    five=await local_minutes.local_five(CODE,DAY,NOW)
    assert [(r['c'],r['v']) for r in five['days'][0]['items']]==[(11,1),(13,None)]


async def test_datahub_publication_writes_only_true_native_bars_and_rejects_partial(local):
    params=dict(full_code=CODE,interval='1',cq='n',st='20261208093000',et='20261208093300')
    def row(hm,p=12,**extra):
        return dict(t=DAY+' '+hm+':00',o=p,h=p,l=p,c=p,v=1,a=p*100,**extra)
    payload=[row('09:30'),row('09:31',cq='f'),row('09:32',dm='000555'),row('09:34')]
    with pytest.raises(IncompleteHistory,match='3 个原生'):
        await local_minutes.publish_history('kline_vip_history',DAY,params,payload)
    store=ParquetStore()
    assert [(r['time'],r['close']) for r in store.read_frequency(CODE,DAY,'1m')]==[(DAY+' 09:30:00',12)]
    await local_minutes.publish_history('kline_vip_history',DAY,params,[row(h,14) for h in time_grid(1)[:4]])
    assert [r['close'] for r in store.read_frequency(CODE,DAY,'1m')]==[12,14,14,14]
    f=next(store.root.rglob('*.parquet'))
    mtime=f.stat().st_mtime_ns
    await local_minutes.publish_history('kline_vip_history',DAY,params,[row(h,14) for h in time_grid(1)[:4]])
    assert f.stat().st_mtime_ns==mtime


def test_indexed_daily_needs_explicit_adjustment_and_matching_store_fingerprint(local,monkeypatch):
    monkeypatch.setattr(local_daily.daily_warehouse,'ROOT',local)
    archive=local/'old.sqlite'
    with sqlite3.connect(archive) as db:
        db.executescript("""CREATE TABLE stock_daily_kline(code,trade_date,open,high,low,close,adjustment,volume);
            INSERT INTO stock_daily_kline VALUES('600198.SH','2026-12-07',10,11,9,10,'f',500),
            ('600198.SH','2026-12-08',100,120,1,100,NULL,500);
        """)
    st=archive.stat()
    with sqlite3.connect(local/'history_index.sqlite3') as db:
        db.executescript('CREATE TABLE datasets(id,path,size,mtime_ns); CREATE TABLE coverage(dataset_id,code,original_code,start,end);')
        db.execute('INSERT INTO datasets VALUES(1,?,?,?)',(str(archive),st.st_size,st.st_mtime_ns))
        db.execute('INSERT INTO coverage VALUES(1,?,?,?,?)',(CODE,CODE+'.SH','2026-12-07',DAY))
    bars,_ = local_daily._indexed_daily(CODE,'2026-12-09')
    assert [(r['t'],r['v'],r['c']) for r in bars]==[('2026-12-07',None,10)]
    assert local_daily._indexed_daily('000555','2026-12-09') is None


async def test_complete_http_to_worker_backfill_on_isolated_postgres(local,monkeypatch,hub):
    import httpx
    from fastapi import FastAPI
    from app.routers.workbench import router
    from app.chart_feed import period_cache
    from sqlalchemy import text
    from app.chart_feed.period_cache import PeriodCache
    from app.chart_feed.period_store import PeriodStore
    from app.datahub import backfill
    # A real nightly backfill holds the shared daily-import flock; isolate it
    # so run_once here is not flipped to busy by live machine activity.
    monkeypatch.setattr(backfill,'daily_history_active',lambda:False)
    # The datahub fixture provides a temporary database at a private Unix socket.
    monkeypatch.setattr(market,'engine',hub)
    monkeypatch.setattr(market,'_recent',_sql_minutes)
    from app.services import market_minute_store
    monkeypatch.setattr(market_minute_store,'engine',hub)
    at=stamp('09:37:24')
    await market_minute_store.write_snapshot(at.date(),[dict(dm=CODE,t=at.isoformat(),p=11,yc=10,
                                                            pc=10,v=100,cje=150000)],at)
    calls=[]
    async def vendor(dataset,params):
        calls.append(dataset)
        return dict(ok=True,data=[dict(t=DAY+' '+hm+':00',o=12,h=12,l=12,c=12,v=2,a=2400)
                                  for hm in time_grid(1)])
    monkeypatch.setattr(backfill,'_single_attempt',vendor)
    service=PeriodCache(PeriodStore(local/'period'),clock=lambda:NOW)
    try:
        monkeypatch.setattr(period_cache,'resolve_period',service.resolve)
        app=FastAPI()
        app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as client:
            url=f'/api/workbench/chart-period/{CODE}?day={DAY}&period=five'
            replies=await asyncio.gather(*(client.get(url) for _ in range(20)))
        assert all(r.status_code==200 and r.headers['X-Data-Gaps']=='239' for r in replies)
        previews=[r.json() for r in replies]
        assert all(p['status']=='partial' and p['days'][0]['items'][0]['price_kind']=='sampled_quote' for p in previews)
        await asyncio.gather(*service.tasks.values())
        async with hub.connect() as conn:
            assert await conn.scalar(text('SELECT count(*) FROM data_gaps'))==1
        assert not calls
        completed=await backfill.run_once()
        assert completed['status']=='ready' and calls==['kline_vip_history']
        restarted=PeriodCache(PeriodStore(local/'period'),clock=lambda:NOW)
        restored=await restarted.resolve(CODE,DAY,'five','n')
        assert restored['status']=='ready' and restored['gaps']['count']==0 and restored['cache']['bars']==241
        assert (await backfill.run_once())['status']=='idle'
        assert len(ParquetStore().read_frequency(CODE,DAY,'1m'))==241
    finally:
        await service.close()


def _public_raw(hm, price=12, qty=3500):
    """Table convention for quality='backfill': left label + exchange close label."""
    end = stamp(hm)
    at = end - timedelta(minutes=1)
    return dict(code=CODE, trade_date=end.date(), minute=at,
                open=Decimal(price), high=Decimal(price), low=Decimal(price),
                price=Decimal(price), volume=Decimal(qty), amount=Decimal(price*qty*100),
                source_at=end, observed_at=end+timedelta(seconds=2))


async def test_public_minute_backfill_only_fills_absent_labels(local, monkeypatch):
    async def fills(code, days, now):
        return [_public_raw('09:31:00', qty=35), _public_raw('09:32:00', 13),
                _public_raw('09:33:00', 0)]  # zero price is rejected
    monkeypatch.setattr(market, '_backfill', fills)
    async def recent(*args):
        return [quote('09:32:16', 12)]  # vendor sampling owns 09:32
    monkeypatch.setattr(market, '_recent', recent)
    rows = (await market.read_market_minutes(CODE, [DAY], NOW))[DAY]
    assert rows['09:31']['price_kind'] == 'public_minute' and rows['09:31']['source'] == 'sina_kline_1m'
    assert rows['09:31']['quality'] == 'backfill' and rows['09:31']['volume_lots'] == 35
    assert rows['09:31']['time'] == DAY + ' 09:31:00'
    assert rows['09:32']['price_kind'] == 'sampled_quote'  # vendor wins the shared minute
    assert '09:33' not in rows
    # A public fill whose receipt is in the future is refused.
    late = _public_raw('09:40:00')
    late['observed_at'] = NOW + timedelta(days=1)
    assert market._backfill_row(late, NOW) is None
    # The stored row must satisfy the table's backfill label convention.
    wrong = _public_raw('09:41:00')
    wrong['source_at'] = wrong['source_at'] - timedelta(minutes=1)
    assert market._backfill_row(wrong, NOW) is None


def sample(hm, price, volume, amount):
    """One snapshot sample: a price point plus the day-to-date counters."""
    return dict(time=DAY + ' ' + hm + ':00', time_hm=hm, close=price,
                cumulative_amount_yuan=amount, _cum_volume=volume,
                price_kind='sampled_quote')


def test_sampled_counter_difference_uses_lots_only_when_scale_is_identified():
    rows = {hm: sample(hm, 10., v, a) for hm, v, a in
            (('09:31', 100., 100000.), ('09:32', 130., 130000.), ('09:33', 140., 140000.))}
    market.sample_counter_volumes(rows)
    assert rows['09:31'].get('volume_lots') is None  # no earlier counter to subtract
    assert (rows['09:32']['volume_lots'], rows['09:32']['amount_yuan']) == (30., 30000.)
    assert rows['09:32']['volume_basis'] == 'sampled_counter_lots'
    assert all(rows[hm].get('open') is None for hm in rows)  # never a candle
    assert all('_cum_volume' not in r for r in rows.values())


def test_sampled_counter_difference_handles_gaps_scale_switches_resets_and_unknown_units():
    gap = {'09:31': sample('09:31', 10., 100., 100000.), '09:34': sample('09:34', 10., 130., 130000.)}
    market.sample_counter_volumes(gap)
    assert all('volume_basis' not in r for r in gap.values())
    # One symbol switches between 手 (ratio 100) and 万手 (ratio 1e6) inside a session.
    switch = {'09:31': sample('09:31', 10., 100., 100000.), '09:32': sample('09:32', 10., 0.0130, 130000.)}
    market.sample_counter_volumes(switch)
    assert switch['09:32']['volume_lots'] == 30.
    unknown = {'09:31': sample('09:31', 10., 100., 100000.), '09:32': sample('09:32', 10., 200., 2000000.)}
    market.sample_counter_volumes(unknown)
    assert all('volume_basis' not in r for r in unknown.values())
    reset = {'09:31': sample('09:31', 10., 100., 100000.), '09:32': sample('09:32', 10., 90., 90000.)}
    market.sample_counter_volumes(reset)
    assert 'volume_basis' not in reset['09:32']


async def test_viewed_quote_keeps_the_snapshot_counter_in_its_minute(local, monkeypatch):
    """Opening a symbol overlays a quote row; the minute's counter must survive."""
    def snap(hm, price, volume, amount):
        at = stamp(hm)
        return dict(code=CODE, trade_date=date.fromisoformat(DAY), minute=at.replace(second=0),
                    price=Decimal(price), prev_close=Decimal(10), volume=Decimal(volume),
                    amount=Decimal(amount), quality='ok', source_at=at,
                    observed_at=at + timedelta(seconds=1))
    rows = [snap('09:31:16', 12, 100, 100000), snap('09:32:16', 13, 130, 130000)]
    async def recent(*args):
        return list(rows)
    monkeypatch.setattr(market, '_recent', recent)
    viewed = [dict(code=CODE, trade_date=date.fromisoformat(DAY), quote_at=stamp('09:32:20'),
                   observed_at=stamp('09:32:21'), price=Decimal('13'), prev_close=Decimal('10'),
                   source='market_quote_multi')]
    async def quotes(*args):
        return viewed
    monkeypatch.setattr(market, '_viewed', quotes)
    now = datetime(2026, 12, 8, 9, 33, tzinfo=SH)
    out = (await market.read_market_minutes(CODE, [DAY], now))[DAY]
    assert out['09:32']['source'] == 'market_quote_multi'  # newer price wins
    assert (out['09:32']['volume_lots'], out['09:32']['volume_basis']) == (30, 'sampled_counter_lots')
