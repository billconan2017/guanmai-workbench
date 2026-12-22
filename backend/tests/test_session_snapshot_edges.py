"""Opening, lunch and closing boundaries using only clocked synthetic packets."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.chart_feed import collector, market_minutes, snapshot_curve
from app.services import market_minute_store, period_sources, workbench
from app.services.data_evidence import SH
from app.youzi import service

DAY = '2026-12-21'
CODE = '002045'


def at(hms):
    return datetime.fromisoformat(DAY+'T'+hms+'+08:00')


def quote(t, v=1000):
    return dict(dm=CODE, src='youzi', t=t.isoformat(), p=10, pc=2, yc=9.8, v=v, amt=v*1000)


async def test_regular_slot_lag_and_recovery(monkeypatch):
    now=at('09:30:08')
    obj=collector.Collector.__new__(collector.Collector)
    obj.clock=lambda: now
    obj._elect=lambda: True
    obj._calendar=AsyncMock(return_value=[DAY])
    fetch=AsyncMock()
    monkeypatch.setattr(service,'realtime_daily_snapshot',fetch)
    monkeypatch.setattr(market_minute_store,'write_youzi_snapshot',AsyncMock(return_value=5000))
    monkeypatch.setattr(snapshot_curve,'refresh',AsyncMock())

    async def sample(hms, lag=0, error=None):
        nonlocal now
        now=at(hms)
        ticks=[dict(quote(now-timedelta(seconds=lag)),dm=f'{i:06d}') for i in range(5000)]
        fetch.return_value=error or dict(status='ready',cached=False,payload=ticks,fetched_at=now.isoformat())
        await obj.youzi_snapshot_slot()

    from app.services.session_hot import hot
    wakes = []
    monkeypatch.setattr(hot,'invalidate',lambda d,codes: wakes.append((d, len(set(codes)))))
    await sample('09:30:08')
    assert wakes == [(DAY,5000)]
    assert fetch.await_args.kwargs['not_before']==at('09:30:00')
    await sample('09:30:31')
    assert fetch.await_count==1
    await sample('09:30:53', lag=61)
    await sample('09:31:08')
    await sample('09:31:31')
    assert fetch.await_count==3
    await sample('09:31:53')
    await sample('09:32:08')
    assert fetch.await_count==4
    await sample('11:30:08')
    await sample('11:30:31')
    await sample('12:30:53')
    assert fetch.await_count==5
    await sample('13:00:08',error=dict(status='empty'))
    await sample('13:00:31')
    assert fetch.await_count==7
    await sample('13:00:53',error=dict(status='error',code='http_429'))
    await sample('13:01:08')
    assert fetch.await_count==8
    await sample('15:00:08',error=dict(status='empty'))
    await sample('15:00:31')
    await sample('15:00:53')
    await sample('15:01:53')
    assert fetch.await_count==10
    obj._calendar=AsyncMock(return_value=['2026-12-18','2026-12-22'])
    await sample('15:02:53')
    await sample('14:59:53')
    assert fetch.await_count==10


async def test_catchup_uses_real_exchange_clock_and_only_until_recovered(monkeypatch):
    # Replay 12-21: every code had a 14:51 price but it expired by 14:52:43.
    now = at('14:51:53')
    job = collector.Collector.__new__(collector.Collector)
    job.clock = lambda: now
    job._elect = lambda: True
    job._calendar = AsyncMock(return_value=[DAY])
    fetch = AsyncMock()
    write = AsyncMock(return_value=5000)
    monkeypatch.setattr(service, 'realtime_daily_snapshot', fetch)
    monkeypatch.setattr(market_minute_store, 'write_youzi_snapshot', write)
    monkeypatch.setattr(snapshot_curve, 'refresh', AsyncMock())

    async def slot(hms, src):
        nonlocal now
        now = at(hms)
        row = quote(at(src))
        fetch.return_value = dict(status='ready', cached=False,
                                  payload=[dict(row, dm=f'{i:06d}') for i in range(5000)],
                                  fetched_at=(now+timedelta(seconds=1)).isoformat())
        await job.youzi_snapshot_slot()

    await slot('14:51:53', '14:51:11')
    assert write.await_args.args[1][0]['t'] == at('14:51:11').isoformat()
    assert write.await_args.args[2] == at('14:51:54')
    await slot('14:52:08', '14:51:41')
    await slot('14:52:31', '14:52:06')
    assert fetch.await_count == 2 and fetch.await_args.kwargs['fast']
    assert fetch.await_args.kwargs['not_before'] == at('14:51:00')
    # A duplicate packet is not a recovery. The :31 fallback remains available.
    await slot('14:52:53', '14:52:10')
    await slot('14:53:08', '14:52:10')
    await slot('14:53:31', '14:52:38')
    assert fetch.await_count == 5
    # Missed :08 (e.g. previous job still running) and a failed write.
    write.side_effect = RuntimeError('test')
    await slot('14:53:53', '14:53:42')
    write.side_effect = None
    await slot('14:54:31', '14:54:05')
    assert fetch.await_count == 7


def test_projection_cannot_count_duplicates_future_or_empty_volume():
    valid = quote(at('14:51:23'))
    old = dict(quote(at('14:51:22')), dm='000001')
    future = dict(quote(at('14:51:55')), dm='000002')
    empty = dict(valid, dm='000003', amt=0)
    assert collector._youzi_coverage([valid, valid, old, future, empty],
                                     at('14:51:54'), at('14:51:00'), at('14:52:53')) == (2,1)


async def test_reject_lunch_packet_at_restart(monkeypatch):
    monkeypatch.setattr(service,'datetime',SimpleNamespace(now=lambda tz:at('13:00:32')))
    call=AsyncMock(return_value=dict(ok=True,data=[dict(code=CODE,uptime=DAY+' 11:31:46')]))
    monkeypatch.setattr(service,'call_retry',call)
    save=AsyncMock(return_value=dict(status='ready'))
    monkeypatch.setattr(workbench,'save_evidence',save)
    result=await service.realtime_daily_snapshot(DAY,True,not_before=at('13:00:00'),fast=True)
    assert result['status']=='empty' and call.await_args.kwargs['attempts']==1
    save.assert_not_awaited()


async def test_opening_floor_point_only_fills_empty_end_label(monkeypatch):
    for name in ('_recent','_viewed','_backfill'):
        monkeypatch.setattr(market_minutes,name,AsyncMock(return_value=[]))
    monkeypatch.setattr(market_minutes.quote_calibrate,'read_minutes',AsyncMock(return_value={}))
    monkeypatch.setattr(market_minutes,'_archives',lambda *_:{})
    monkeypatch.setattr(market_minutes,'_merged',lambda *_:[])
    stamp=at('13:00:12')
    seen=at('13:00:32')
    assert snapshot_curve.index_receipt(DAY,1,seen,[quote(stamp)])==1
    data=await market_minutes.read_market_minutes(CODE,[DAY],at('13:01:43'))
    assert set(data[DAY])=={'13:01'}
    first=data[DAY]['13:01']
    assert first['time']==DAY+' 13:01:00' and first['volume_lots'] is None
    assert first['source_at']==stamp.isoformat() and first['open'] is None
    sample=dict(trade_date=stamp.date(),code=CODE,minute=at('13:00:00'),price=10,
                prev_close=9.8,amount=1_000_000,volume=1000,quality='ok',source_at=stamp,
                batch_id='130032',observed_at=seen)
    read=AsyncMock(return_value=[sample])
    monkeypatch.setattr(market_minutes,'_recent',read)
    monkeypatch.setattr(snapshot_curve,'read',lambda *_:{})
    assert (await market_minutes.read_market_minutes(CODE,[DAY],at('13:01:43')))[DAY]['13:01']['source_at']==stamp.isoformat()
    read.return_value.append(dict(sample,minute=at('13:01:00'),source_at=at('13:01:17'),
                                  observed_at=at('13:01:31'),price=10.1))
    assert (await market_minutes.read_market_minutes(CODE,[DAY],at('13:01:43')))[DAY]['13:01']['close']==10.1


def test_no_synthetic_lunch_counter_or_unverified_lots():
    for i,t in enumerate(['11:30:11','13:00:11','13:01:11','13:02:11','13:03:11','13:04:11']):
        snapshot_curve.index_receipt(DAY,i,at(t)+timedelta(seconds=10),[quote(at(t),1000+i)])
    dots=snapshot_curve.read(CODE,at('13:05:00'))
    key=DAY+' 13:05:00'
    r=dict(complete=True,volume_basis='sampled_counter',price_kind='sampled_quote_ohlc',pc=9.8)
    period_sources._chart_counters({key:r},dots)
    assert (r['v'],r['a'],r['volume_basis'])==(5,5000,'sampled_counter_lots')
    dots.pop('11:30')
    assert snapshot_curve.turnover(dots,at('13:00:00'),at('13:05:00')) is None


@pytest.mark.parametrize('native',[False,True])
async def test_not_final_until_closing_candle(monkeypatch,native):
    key=DAY+' 15:00:00'
    sampled=dict(t=key,o=10,h=10,l=10,c=10,v=0,amount=0,quality='ok',complete=True,
                 source_at=at('14:59:47').isoformat(),observed_at=at('15:00:14').isoformat())
    real=dict(sampled,complete=True,source='本地原生1分钟合成',c=10.1,h=10.1,v=25,a=25000)
    monkeypatch.setattr(period_sources,'local_native_fives',lambda *_:{key:real} if native else {})
    monkeypatch.setattr(period_sources.minute_bars,'bars5',AsyncMock(return_value=[sampled]))
    monkeypatch.setattr(snapshot_curve,'read',lambda *_:{})

    async def body(*args,local_five):
        return dict(items=list(local_five.values()),gaps=period_sources.local_minutes._gaps(
            [] if key in local_five else [key]),status='ready')
    monkeypatch.setattr(period_sources.local_minutes,'_bars_body',body)
    reply=await period_sources._five_day(CODE,DAY,at('15:00:00'),at('15:00:43'))
    row,=reply['items']
    if native:
        assert row['c']==10.1 and row['complete'] and not row.get('closing_pending')
    else:
        assert row['closing_pending'] and not period_sources._usable_for_hour(row)
        assert reply['gaps']['missing_times']==[key] and reply['status']=='partial'
    assert sampled['complete'] and 'closing_pending' not in sampled
