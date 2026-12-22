"""Local, presentation-only aggregation of end-labelled merge receipts."""
from datetime import datetime, timedelta

import pytest

from app.chart_feed import local_minutes, published_candles
from app.services import merge_sources, period_sources as periods

DAY = '2026-12-21'
CODE = '920476'
OPEN = datetime.fromisoformat(DAY + 'T09:30:00+08:00')
NOON = OPEN.replace(hour=12)


def candle(index, *, code=CODE, source='youzi', price=10, lots=5, seen=NOON):
    stamp = OPEN + timedelta(minutes=index if index<=120 else index+90)
    return merge_sources.candle(
        symbol=code, ts=stamp, src=source, fetched_at=seen,
        source={'youzi':'youzi_xmin_1m', 'liangmai':'kline_vip_history'}[source],
        open=price, close=price, high=price, low=price,
        volume_lots=lots, amount_yuan=price*100*lots if lots is not None else None,
        auction_included=index==1 and source=='youzi')


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('GUANMAI_CHART_ROOT', str(tmp_path/'chart_bars'))
    async def calendar(*_):
        return 'open', [DAY], None
    async def empty(*_):
        return []
    async def absent(*_):
        return {}
    monkeypatch.setattr(local_minutes, 'window', calendar)
    monkeypatch.setattr(local_minutes, '_archive', empty)
    monkeypatch.setattr(local_minutes, '_zip_bars', absent)
    monkeypatch.setattr(periods.minute_bars, 'bars5', empty)


async def test_public_fill_closes_two_hours_and_four_hour_forming_only_after_receipt():
    merge_sources.publish([candle(i, lots=0 if i==2 else 5) for i in range(1,121)])
    past = await periods.build_fives(CODE, DAY, NOON-timedelta(seconds=1))
    assert past['items']==[] and len(past['gaps']['missing_times'])==24
    five = await periods.build_fives(CODE, DAY, NOON)
    assert len(five['items'])==24 and five['gaps']['count']==0
    first = five['items'][0]
    assert first['source']=='柚子1分钟合成' and first['input_sources']==['youzi_xmin_1m']
    assert first['auction_included'] and first['v']==20 and first['a']==20_000
    assert all(periods._usable_for_hour(r) for r in five['items'])
    hour = await periods._hour_window(CODE, DAY, NOON, '1h')
    assert len(hour['items'])==2 and sum(b['v'] for b in hour['items'])==595
    four = await periods._hour_window(CODE, DAY, NOON, '4h')
    assert four['items']==[] and four['forming']['asof']==DAY+' 11:30:00'
    assert four['forming']['complete'] is False and four['forming']['v']==595
    # A post-close receipt counts in a later chart, never a cutoff before
    # the actual receipt. Do not manufacture 12:xx candles across lunch.
    seen = NOON.replace(hour=15, minute=2)
    merge_sources.publish([candle(i, seen=seen) for i in range(121,241)])
    after = await periods._hour_window(CODE, DAY, seen, '4h')
    assert [r['v'] for r in after['items']]==[1195] and not after.get('forming')


async def test_version_refreshes_earlier_gap_not_another_symbol_or_wrong_clock():
    first = [candle(i) for i in range(1,61) if i!=2]
    merge_sources.publish(first)
    stamp = published_candles.revision(CODE,[DAY],NOON)
    hour = await periods._hour_window(CODE, DAY, NOON, '1h')
    assert not hour['items'] and DAY+' 09:35:00' in hour['gaps']['missing_times']
    merge_sources.publish([candle(2,code='600519'), candle(2,seen=NOON+timedelta(seconds=5))])
    assert published_candles.revision(CODE,[DAY],NOON)==stamp
    now = NOON+timedelta(seconds=6)
    assert published_candles.revision(CODE,[DAY],now)!=stamp
    hour = await periods._hour_window(CODE,DAY,now,'1h')
    assert len(hour['items'])==1 and hour['items'][0]['v']==300


def test_native_wins_public_qty_only_on_exact_prices_no_snapshot_fabrication():
    merge_sources.publish([candle(i) for i in range(1,16)]+[
        candle(2, source='liangmai', price=11),
        candle(3, source='liangmai', lots=None),
        candle(6, source='liangmai', price=12, lots=None),
        dict(candle(11,source='liangmai'),source='market_snapshot_all')])
    bars = periods.local_native_fives(CODE,DAY,NOON)
    first = bars[DAY+' 09:35:00']
    assert first['v']==25 and first['a']==25_500 and first['h']==11
    assert first['input_sources']==['kline_vip_history','youzi_xmin_1m']
    second = bars[DAY+' 09:40:00']
    assert second['h']==12 and second['v'] is None and not periods._usable_for_hour(second)
    assert DAY+' 09:45:00' not in bars


async def test_reported_native_hour_and_five_retain_priority(monkeypatch):
    merge_sources.publish([candle(i) for i in range(1,61)])
    async def published(code,days,interval):
        stamp = '10:30:00' if interval==60 else '09:35:00'
        return [dict(t=DAY+' '+stamp, o=12,h=12,l=12,c=12,v=6,a=7200)]
    monkeypatch.setattr(local_minutes,'_archive',published)
    five = await periods.build_fives(CODE, DAY, NOON)
    assert five['items'][0]['source']=='量脉原生5分钟' and five['items'][0]['v']==6
    hour = await periods._hour_window(CODE, DAY, NOON, '1h')
    assert hour['items'][0]['source']=='量脉原生60分钟' and hour['items'][0]['c']==12
