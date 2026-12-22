from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from pathlib import Path
import sys

import pytest

from app.chart_feed import snapshot_curve as curve, market_minutes as market
from app.services import merge_sources
from app.services.data_evidence import SH
from app.market_hours import time_grid

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts import chart_session_fill as repair

DAY='2026-12-21'
CODE='600519'
AT=datetime.fromisoformat(DAY+'T10:03:02+08:00')


def quote(t='10:02:51',**kw):
    return dict(dict(dm=CODE,src='youzi',p=10,yc=9.8,v=30000,amt=30000000,
                     o=9.8,l=9.7,h=10.5,t=DAY+' '+t),**kw)


def test_price_index_no_counter_or_false_ohlc_and_no_relabelling():
    assert not curve.read(CODE,AT)
    assert curve.index_receipt(DAY,1,AT,[quote(),quote('10:02:17',p=8)])==1
    assert curve.index_receipt(DAY,1,AT,[quote(p=9)])==0
    assert not curve.read(CODE,AT-timedelta(seconds=1))
    row=curve.read(CODE,AT)['10:02']
    assert row['source_at'].endswith('10:02:51+08:00') and row['observed_at']==AT.isoformat(timespec='microseconds')
    assert row['close']==10 and row['price_kind']=='sampled_quote'
    assert all(row[k] is None for k in ('volume_lots','amount_yuan','open','high','low'))
    assert curve.index_receipt(DAY,2,AT,[quote('10:02:59',p=10.1)])==1
    assert list(curve.read(CODE,AT))==['10:02']
    assert curve.read(CODE,AT)['10:02']['close']==10.1
    assert curve.stored_ids(DAY)=={1,2}


def test_bad_snapshot_rejected():
    assert curve.index_receipt(DAY,5,AT,[quote(p=0),quote('10:03:10'),quote('09:55:50'),
        quote(t='2026-12-18 10:02:55'),quote(src='sina'),quote(dm='000001.SH'),quote(p='NaN')])==0
    assert not curve.read(CODE,AT)
    assert not curve.index_receipt(DAY,7,AT.replace(hour=12),[quote('12:02:59')])
    with pytest.raises(ValueError):
        curve.index_receipt('2026-12-18',8,AT,[])


async def test_index_uses_only_gaps_never_overwrites_real_candles(monkeypatch):
    curve.index_receipt(DAY,7,AT,[quote()])
    curve.index_receipt(DAY,8,AT,[quote('10:01:52')])
    for name in ('_recent','_viewed','_backfill'):
        monkeypatch.setattr(market,name,AsyncMock(return_value=[]))
    monkeypatch.setattr(market.quote_calibrate,'read_minutes',AsyncMock(return_value={}))
    monkeypatch.setattr(market,'_archives',lambda *_:{})
    bar=merge_sources.candle(symbol=CODE,ts=DAY+' 10:01:00',src='youzi',source='youzi_xmin_1m',
        fetched_at=AT,open=9.7,high=9.9,low=9.6,close=9.8,volume_lots=1,amount_yuan=980)
    monkeypatch.setattr(market,'_merged',lambda *_:[bar])
    rows=(await market.read_market_minutes(CODE,[DAY],AT))[DAY]
    assert rows['10:01']['close']==9.8 and rows['10:01']['source']=='youzi_xmin_1m'
    assert rows['10:02']['close']==10 and rows['10:02']['source']==curve.API
    assert rows['10:02']['amount_yuan'] is None and rows['10:02']['volume_lots'] is None


def test_lunch_fill_no_trading_or_lookahead_and_resume(tmp_path):
    assert repair.window(AT) is None
    assert repair.window(AT.replace(hour=12))=='11:30'
    assert repair.window(AT.replace(hour=13)) is None
    assert repair.window(AT.replace(hour=15))=='15:00'
    ticks=time_grid(1)[1:121]
    data=[merge_sources.candle(symbol=CODE,ts=DAY+' '+t+':00',src='youzi',source='youzi_xmin_1m',
        fetched_at=AT.replace(hour=12),open=10,high=10,low=10,close=10,volume_lots=2,amount_yuan=2000)
        for t in ticks]
    merge_sources.publish(data[:12]+data[13:],root=tmp_path)
    assert repair.missing(DAY,'11:30',[CODE],tmp_path)==[CODE]
    merge_sources.publish([data[12]],root=tmp_path)
    assert not repair.missing(DAY,'11:30',[CODE],tmp_path)
    assert repair.missing(DAY,'15:00',[CODE],tmp_path)==[CODE]
    assert not merge_sources.read_bars(DAY,CODE,root=tmp_path,as_of=AT)


def test_settled_no_trade_minute_does_not_invent_zero_for_moving_price():
    prev=dict(code=CODE,time=DAY+' 10:02:00',price_kind='sampled_quote',close=10)
    bar=merge_sources.candle(symbol=CODE,ts=prev['time'],src='youzi',source='youzi_xmin_1m',
        fetched_at=AT,open=10,high=10,low=10,close=10,volume_lots=0,amount_yuan=0)
    assert market.prefer_published_minute(prev,bar,AT)
    assert not market.prefer_published_minute(prev,dict(bar,high=10.1),AT)
    assert not market.prefer_published_minute(prev,dict(bar,volume_lots=None),AT)
    later=dict(prev,close=10.1,source_at=DAY+' 10:02:40')
    before=dict(code=CODE,time=DAY+' 10:01:00',close=10,price_kind='public_minute')
    assert market.prefer_published_minute(later,bar,AT,previous=before)
    assert not market.prefer_published_minute(later,bar,AT)
    assert not market.prefer_published_minute(later,bar,AT,previous=dict(before,close=10.1))
    assert not market.prefer_published_minute(later,bar,AT,previous=dict(before,code='000001'))
    assert not market.prefer_published_minute(later,bar,AT,previous=dict(before,price_kind='sampled_quote'))
    for stamp in (None,DAY+' 10:02:00',DAY+' 10:03:00'):
        assert not market.prefer_published_minute(dict(later,source_at=stamp),bar,AT,previous=before)


async def test_fractional_lots_need_matching_ohlc_turnover_and_real_time(monkeypatch):
    from app.chart_feed import published_candles
    at=AT.replace(hour=12,minute=6)
    class Clock:
        @classmethod
        def now(cls,tz):
            return at
    monkeypatch.setattr(repair,'datetime',Clock)
    t=DAY+' 10:02:00'
    base=merge_sources.candle(symbol=CODE,ts=t,src='youzi',source='youzi_xmin_1m',
        fetched_at=AT,open=15.7,high=15.7,low=15.7,close=15.7,volume_lots=None,amount_yuan=659)
    merge_sources.publish([base])
    alt=dict(base,src='sina',source='sina_kline_1m',volume_lots=.42,amount_yuan=659.4)
    for change in ({'symbol':'000001.SZ'},{'amount_yuan':662},{'volume_lots':.35},
                   {'high':15.8},{'volume_lots':.421},{'ts':DAY+' 10:03:00'}):
        assert not market.confirmed_odd_lot(base,dict(alt,**change))
    assert repair.odd_lot_codes(DAY,'11:30')=={CODE}
    minute=AT.replace(minute=2,second=0).isoformat()
    transport=AsyncMock(return_value=[dict(minute=minute,source_at=minute,fetched_at=at.isoformat(),
        open=15.7,high=15.7,low=15.7,price=15.7,volume=.42,amount=659.4,src='sina')])
    monkeypatch.setattr(repair.sina,'fetch_minutes',transport)
    assert await repair.odd_lots(DAY,'11:30',[CODE])==dict(requested=1,verified=1,published=1)
    assert market.chart_minutes(CODE,DAY,AT)[0]['volume_lots'] is None
    assert market.chart_minutes(CODE,DAY,at)[0]['volume_lots']==.42
    assert published_candles._bars(CODE,DAY,at)[0]['amount_yuan']==659.4
    assert merge_sources.read_bars(DAY,CODE)[0]['src']=='youzi'
    assert (await repair.odd_lots(DAY,'11:30',[CODE]))['requested']==0


@pytest.mark.parametrize('gap',[1,2])
def test_close_tail_requires_trade_exact_overlap_and_explicit_zero(gap):
    at=AT.replace(hour=11,minute=45)
    times=[t for t in time_grid(1) if '09:30'<t<='11:30']
    bars=[dict(ts=f'{DAY} {t}:00',open=10,high=10,low=10,close=10,volume_lots=2,amount_yuan=2000)
          for t in times[:-gap]]
    slots=repair.tail_plan(DAY,'11:30',bars)
    assert len(slots)==gap+2
    data=[dict(t=t.strftime('%Y-%m-%d %H:%M:%S'),o=10,h=10,l=10,c=10,v=0,a=0) for t in slots]
    def check(raw):
        return repair.verified_tail(CODE,DAY,bars,slots,dict(ok=True,data=raw),at)
    filled=check(data)
    assert len(filled)==gap and all(r['volume_lots']==r['amount_yuan']==0 for r in filled)
    assert filled[-1]['time']==DAY+' 11:30:00'
    assert not check(data[:-1])
    assert not check([*data,data[-1]])
    assert not check([dict(data[0],h=11),*data[1:]])
    for change in (dict(a=None),dict(a=5),dict(h=11),dict(dm='600000'),dict(sf=1)):
        assert not check([*data[:-1],dict(data[-1],**change)])
    assert not repair.tail_plan(DAY,'11:30',[dict(r,amount_yuan=0,volume_lots=0) for r in bars])
    assert not repair.tail_plan(DAY,'11:30',bars[1:])
    assert not repair.tail_plan(DAY,'11:30',[])


def test_reported_bj_five_covers_only_its_period_after_receipt():
    import json
    from app.chart_feed import published_candles
    from app.services.period_sources import local_native_fives
    code='920033'
    at=AT.replace(hour=12)
    raw=dict(code=code,t=DAY+' 11:30:00',open=10,high=10,low=10,close=10,volume=3,amount=3000)
    candles=[merge_sources.candle(symbol=code,ts=f'{DAY} 11:{n}:00',src='youzi',source='youzi_xmin_1m',
        fetched_at=at,open=10,high=10,low=10,close=10,volume_lots=1,amount_yuan=1000)
        for n in (26,27,28)]
    bar=repair.checked_five(code,DAY,'11:30',[raw],at,candles)
    assert bar['complete'] and bar['source_api']=='youzi_xmin_5m'
    for broken in (dict(high=11),dict(amount=3010),dict(code='920035'),dict(t=DAY+' 11:29:00')):
        assert not repair.checked_five(code,DAY,'11:30',[dict(raw,**broken)],at,candles)
    assert not repair.checked_five(code,DAY,'11:30',[raw],AT,candles)
    path=published_candles.tail_path(DAY)
    path.parent.mkdir(exist_ok=True,parents=True)
    path.write_text(json.dumps({code:{'11:30':bar}}))
    assert not published_candles.tail_bars(code,DAY,at-timedelta(seconds=1))
    assert not published_candles.tail_bars('920030',DAY,at)
    assert local_native_fives(code,DAY,at)[raw['t']]['source_api']=='youzi_xmin_5m'
    assert not market.chart_minutes(code,DAY,at)


def test_unverifiable_minute_size_uses_known_reported_five_without_inventing_one():
    import json
    from app.chart_feed import published_candles
    from app.services.period_sources import local_native_fives
    at=AT.replace(hour=12)
    stamp=DAY+' 10:10:00'
    candles=[merge_sources.candle(symbol=CODE,ts=f'{DAY} 10:{n:02d}:00',src='youzi',source='youzi_xmin_1m',
        fetched_at=at,open=10,high=10,low=10,close=10,volume_lots=1 if n!=8 else None,
        amount_yuan=1000 if n!=8 else 200) for n in range(6,11)]
    merge_sources.publish(candles)
    assert repair.uncertain_intervals(DAY,'11:30')=={CODE:{'10:10'}}
    raw=dict(code=CODE,t=stamp,open=10,high=10,low=10,close=10,volume=4,amount=4200)
    seen=at+timedelta(minutes=1)
    bar=repair.checked_five(CODE,DAY,'10:10',[raw],seen,candles)
    path=published_candles.tail_path(DAY)
    path.parent.mkdir(exist_ok=True,parents=True)
    path.write_text(json.dumps({CODE:{'10:10':bar}}))
    assert local_native_fives(CODE,DAY,at)[stamp]['v'] is None
    saved=local_native_fives(CODE,DAY,seen)[stamp]
    assert saved['source_api']=='youzi_xmin_5m' and saved['a']==4200
    assert market.chart_minutes(CODE,DAY,seen)[2]['volume_lots'] is None
    assert not repair.checked_five(CODE,DAY,'10:10',[raw],seen,candles[:-1])
