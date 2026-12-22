"""Isolated live display tests. No gateway, scheduler or server database."""
from datetime import datetime, timedelta

import pytest

from app.chart_feed import local_trend, market_minutes as market, reader
from app.chart_feed.store import ParquetStore
from app.chart_feed.validation import validate_session
from app.services.data_evidence import SH

CODE, DAY = '000812', '2026-12-14'


def at(clock):
    return datetime.fromisoformat(f'{DAY}T{clock}').replace(tzinfo=SH)


class Clock(datetime):
    @classmethod
    def now(cls, tz):
        return at('09:47:02').astimezone(tz)


def bar(hm, price=4.15, **changes):
    stamp=at(hm)
    return dict(dict(code=CODE, t=stamp.isoformat(), source_at=stamp.isoformat(),
                     observed_at=at('09:47:01').isoformat(),source='kline_vip_history',
                     quality='calibrated', o=price, h=price+.03, l=price-.03, c=price,
                     v=10734, amount=4467176), **changes)


def quote(time, **changes):
    stamp=at(time)
    return dict(dict(code=CODE,trade_date=stamp.date(),source='market_quote_multi',price=4.11,
                     prev_close=4.07,quote_at=stamp,observed_at=stamp+timedelta(seconds=2)), **changes)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    data = dict(bars=[], samples=[], quotes=[])
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path))
    for module in (reader, local_trend):
        monkeypatch.setattr(module,'datetime',Clock)

    async def recent(code, days, now):
        return data['samples']

    async def viewed(code, day, now):
        assert code==CODE and day.isoformat()==DAY
        return data['quotes']

    async def minutes(codes, day, asof):
        assert codes==[CODE] and day==DAY and asof==Clock.now(SH)
        return {CODE:data['bars']}

    monkeypatch.setattr(market,'_recent',recent)
    monkeypatch.setattr(market,'_viewed',viewed)
    monkeypatch.setattr(market,'_archives',lambda *_:{})
    async def no_fills(*_):
        return []
    monkeypatch.setattr(market,'_backfill',no_fills)
    monkeypatch.setattr(market.quote_calibrate,'read_minutes',minutes)
    return data


async def missing(*_):
    return dict(status='missing',reason='no Parquet',source_time=None)


async def test_live_calibration_trend_and_sse_same_minute_revision(archive):
    archive['samples']=[dict(code=CODE,trade_date=at('09:31').date(),minute=at('09:31'),
        price=4.02,prev_close=4.07,amount=20000,quality='ok',
        source_at=at('09:31:42'),observed_at=at('09:32:11'))]
    snapshots=reader.LocalSnapshots(ParquetStore(),missing,probe_seconds=0,market_reader=market.read_market_minutes)
    first=await snapshots.read(CODE,DAY)
    assert len(first['rows'])==1 and first['quality']['stale']
    archive['bars']=[bar('09:%02d'%m) for m in range(31,47)]
    current=await snapshots.read(CODE,DAY)
    event,patch=reader.stream_event(first,current)
    assert event=='bars' and patch['base']==first['version'] and len(patch['rows'])==16
    assert current['collection']['status']=='fresh' and current['collection']['reason'] is None
    assert current['collection']['source_time']==at('09:46').isoformat()
    assert current['quality']['missing_times']==['09:30','09:47']
    row=current['rows'][-1]
    assert row['source']=='kline_vip_history' and row['price_kind']=='calibrated_1m'
    assert (row['close'],row['volume_lots'],row['amount_yuan'],row['previous_close'])==(4.15,10734,4467176,4.07)
    assert row['observed_at']==at('09:47:01').isoformat()
    trend=await local_trend.local_trend(CODE,DAY)
    # quality 里 09:30 仍记录，但 1m 缺 09:30 不算缺口 → gaps.count 只剩 09:47
    assert trend['anchor_close']==4.07 and trend['cache']['bars']==16 and trend['gaps']['count']==1
    assert trend['stale']==current['quality']['stale']==False
    assert trend['days'][0]['items'][-1]['pct']==round((4.15/4.07-1)*100,4)
    archive['bars'][1]=bar('09:32',price=4.16)
    corrected=await snapshots.read(CODE,DAY)
    event,patch=reader.stream_event(current,corrected)
    assert event=='bars' and len(patch['rows'])==1 and patch['rows'][0]['close']==4.16
    assert not list(ParquetStore().root.rglob('*.parquet'))


async def test_viewed_observations_are_points_only_and_scoped(archive):
    archive['quotes']=[quote('09:24'),quote('09:30',source='auction_poll'),quote('09:30:10',code='000530'),
                       quote('09:31:11'),quote('09:31:15',source='market_quote',price=4.12),
                       quote('09:32',observed_at=at('09:32:21')),quote('09:33',observed_at=at('09:32')),
                       quote('09:34',trade_date=at('09:34').date()-timedelta(days=1)),quote('09:47:01')]
    archive['bars']=[bar('09:30'),bar('09:32',source='auction_poll'),bar('09:33',code='000530'),bar('09:34',quality='repeat'),
                     bar('09:35',observed_at=at('09:48').isoformat()),bar('09:36',t='2026-12-11 09:36:00'),
                     bar('09:37',c=6),bar('09:38',observed_at=at('09:37').isoformat()),
                     bar('09:39:01'),bar('09:48'),bar('09:41',v=None)]
    rows=(await market.read_market_minutes(CODE,[DAY],Clock.now(SH)))[DAY]
    assert set(rows)=={'09:31','09:41'}
    point=rows['09:31']
    assert point['source']=='market_quote' and point['close']==4.12 and point['price_kind']=='sampled_quote'
    assert all(point[key] is None for key in ('open','high','low','volume_lots','amount_yuan','avg_price'))
    assert rows['09:41']['amount_yuan'] is None and rows['09:41']['volume_lots'] is None
    assert await market.read_market_minutes(CODE,['2026-12-11'],Clock.now(SH))=={}


async def test_native_one_minute_survives_broader_five_minute_partition(archive):
    store=ParquetStore()
    def save(freq,times,price):
        rows=[dict(code=CODE,date=DAY,time=f'{DAY} {hm}:00',frequency=freq,source='test-native',
                   open=price,high=price,low=price,close=price,volume_lots=1,amount_yuan=100*price,
                   previous_close=4.07) for hm in times]
        store.upsert(validate_session(CODE,DAY,freq,rows,now=Clock.now(SH)))
    save('5m',['09:35','09:40','09:45'],4.1)
    archive['bars']=[bar('09:35')]
    snapshots=reader.LocalSnapshots(store,missing,probe_seconds=0,market_reader=market.read_market_minutes)
    first=await snapshots.read(CODE,DAY)
    assert first['frequency']=='1m' and first['rows'][0]['close']==4.15
    assert first['rows'][1]['price_kind']=='native_close' and first['rows'][1]['volume_lots'] is None
    assert first['rows'][0]['previous_close']==4.07
    assert first['collection']['source_time']==DAY+' 09:45:00' and first['collection']['status']=='stale'
    save('1m',['09:35','09:44'],4.12)
    second=await snapshots.read(CODE,DAY)
    event,patch=reader.stream_event(first,second)
    assert event=='bars' and [r['close'] for r in patch['rows']]==[4.12,4.12]
    assert second['collection']['source_time']==DAY+' 09:45:00' and second['collection']['status']=='stale'
    trend=await local_trend.local_trend(CODE,DAY)
    assert [(r['time'],r['c']) for r in trend['days'][0]['items']]==[
        ('09:35',4.12),('09:40',4.1),('09:44',4.12),('09:45',4.1)]


async def test_supplement_fails_independently(archive,monkeypatch):
    async def unavailable(*args):
        raise OSError('temporarily unavailable')
    archive['quotes']=[quote('09:45:51')]
    monkeypatch.setattr(market.quote_calibrate,'read_minutes',unavailable)
    rows=(await market.read_market_minutes(CODE,[DAY],Clock.now(SH)))[DAY]
    assert rows['09:45']['close']==4.11


async def test_previous_close_conflict_is_not_resolved_by_bar_order(archive):
    archive['quotes']=[quote('09:31:05'),quote('09:33:13',prev_close=4.10)]
    archive['bars']=[bar('09:32')]
    trend=await local_trend.local_trend(CODE,DAY)
    assert trend['anchor_close'] is None and trend['stale']
    assert all(point['pct'] is None for point in trend['days'][0]['items'])


async def test_same_session_quote_corrects_old_cached_baseline_without_rewriting_native(archive):
    store=ParquetStore()
    rows=[dict(code=CODE,date=DAY,time=DAY+' 09:31:00',frequency='1m',source='kline_vip_history',
               open=13.1,low=13,high=13.3,close=13.24,previous_close=11.72)]
    store.upsert(validate_session(CODE,DAY,'1m',rows,now=Clock.now(SH)))
    archive['quotes']=[quote('09:31:42',price=13.13,prev_close=12.89)]
    trend=await local_trend.local_trend(CODE,DAY)
    assert trend['anchor_close']==12.89
    point=trend['days'][0]['items'][0]
    assert point['c']==13.24 and round(point['pct'],2)==2.72
    assert store.read_frequency(CODE,DAY,'1m')[0]['previous_close']==11.72
