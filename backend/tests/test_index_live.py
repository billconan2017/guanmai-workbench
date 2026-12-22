"""Live index minute tape: honest receipts, one batch per minute, restart-safe."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import pytest_asyncio

from app.services import terminal_evidence as te
from app.services.data_evidence import SH

DAY = '2026-12-14'
PRIOR = '2026-12-11'


class Clock(datetime):
    stamp = datetime(2026, 12, 14, 10, 0, 30, tzinfo=SH)

    @classmethod
    def now(cls, tz=None):
        return cls.stamp.astimezone(tz)


@pytest_asyncio.fixture
async def live(tmp_path, monkeypatch):
    monkeypatch.setattr(te, 'datetime', Clock)
    monkeypatch.setattr(te, 'LIVE_DIR', tmp_path / 'index-live')
    monkeypatch.setattr(te, 'INDEX_DIR', tmp_path / 'index_bars')
    monkeypatch.setattr(te, '_live_points', {})
    monkeypatch.setattr(te, '_live_loaded', set())
    monkeypatch.setattr(te, '_live_day', None)
    monkeypatch.setattr(te, '_live_minute', None)
    monkeypatch.setattr(te, '_fives_state', {})
    monkeypatch.setattr(te, '_strip_cache', {})
    monkeypatch.setattr(te, '_strip_refreshing', set())
    Clock.stamp = datetime(2026, 12, 14, 10, 0, 30, tzinfo=SH)
    calls = []

    async def call(api, params=None, ttl=0, **kw):
        calls.append((api, dict(params or {})))
        price = {'000001.SH': 3600.0, '399001.SZ': 11000.0,
                 '399006.SZ': 2300.0, '899050': 1200.0}[params['index_code']]
        return {'ok': True, 'data': {'p': price, 't': Clock.stamp.strftime('%Y-%m-%d %H:%M:%S')},
                '_meta': {}}

    import app.services.workbench as wb
    monkeypatch.setattr(wb, 'liangmai', SimpleNamespace(call=call))
    monkeypatch.setattr(te, 'stored_calendar', AsyncMock(return_value=[PRIOR, DAY]))
    yield SimpleNamespace(calls=calls, tmp=tmp_path)
    # The TTL cache is module-level; without this a cached day leaks into the
    # next test and its first call never reaches the transport.
    await te.live_index_points.close()
    await te.index_strip.close()


def _receipt(price, when, ok=True):
    return {'ok': ok, 'data': {'p': price, 't': when}, '_meta': {}}


def test_tick_accepts_only_dated_session_prices_and_never_regresses(monkeypatch):
    monkeypatch.setattr(te, 'datetime', Clock)
    monkeypatch.setattr(te, '_live_points', {})
    Clock.stamp = datetime(2026, 12, 14, 10, 0, 30, tzinfo=SH)
    te._live_tick('000001', DAY, _receipt(3600, DAY + ' 10:00:10'))
    te._live_tick('000001', DAY, _receipt(3610, DAY + ' 10:00:50'))
    assert te._live_points['000001']['points'] == {'10:00': 3610}
    # Regressing source minute, off-session stamp, other day, bad price: all refused.
    te._live_tick('000001', DAY, _receipt(1, DAY + ' 09:59:00'))
    te._live_tick('000001', DAY, _receipt(1, DAY + ' 12:00:00'))
    te._live_tick('000001', DAY, _receipt(1, '2026-12-11 10:01:00'))
    te._live_tick('000001', DAY, _receipt(0, DAY + ' 10:01:00'))
    te._live_tick('000001', DAY, _receipt(3600, DAY + ' 10:01:00', ok=False))
    te._live_tick('000001', DAY, {'ok': True, 'data': {}, '_meta': {'dataMissing': True}})
    # A vendor clock minutes ahead cannot date a future point.
    Clock.stamp = datetime(2026, 12, 14, 10, 0, 30, tzinfo=SH)
    te._live_tick('000001', DAY, _receipt(1, DAY + ' 10:05:00'))
    assert te._live_points['000001']['points'] == {'10:00': 3610}


async def test_one_batch_per_minute_shared_and_persisted(live):
    first = await te.live_index_points(DAY)
    assert [c[0] for c in live.calls] == ['idx_realtime'] * 3 + ['idx_bj_realtime']
    assert live.calls[-1][1] == {'index_code': '899050'}  # BJ rejects the .BJ suffix
    assert first['000001'] == {'10:00': 3600.0}
    # Same minute: no new transport even after the single-flight TTL expires.
    await te.live_index_points.close()
    again = await te.live_index_points(DAY)
    assert len(live.calls) == 4 and again == first
    assert (te.LIVE_DIR / (DAY + '.json')).is_file()
    # Next minute: one more batch, the tape extends and the file follows.
    Clock.stamp += timedelta(seconds=60)
    third = await te.live_index_points(DAY)
    assert len(live.calls) == 8
    assert third['000001'] == {'10:00': 3600.0, '10:01': 3600.0}
    saved = json.loads((te.LIVE_DIR / (DAY + '.json')).read_bytes())
    assert saved['399006'] == {'10:00': 2300.0, '10:01': 2300.0}


async def test_restart_reloads_receipts_without_new_transport(live):
    await te.live_index_points(DAY)
    await te.live_index_points.close()
    # Simulate a process restart: memory and batch key gone, disk kept, same minute.
    te._live_points.clear()
    te._live_loaded.clear()
    te._live_day = te._live_minute = None
    restored = await te.live_index_points(DAY)
    assert restored['000001'] == {'10:00': 3600.0}
    assert len(live.calls) == 4
    # The reload must not lose the tape nor re-key the batch for this minute.
    assert te._live_minute == '10:00'


async def test_outside_session_serves_collected_points_without_transport(live, monkeypatch):
    async def no_public(symbol, datalen=250):
        return []
    monkeypatch.setattr(te, '_sina_index_minutes', no_public)
    monkeypatch.setattr(te, '_sina_state', {})
    await te.live_index_points(DAY)
    await te.live_index_points.close()
    Clock.stamp = datetime(2026, 12, 14, 15, 30, tzinfo=SH)
    served = await te.live_index_points(DAY)
    assert served['000001'] == {'10:00': 3600.0}
    assert len(live.calls) == 4
    # Another day never inherits today's tape.
    assert await te.live_index_points('2026-12-15') == {}


async def test_strip_merges_live_minutes_over_warehouse_base(live, monkeypatch):
    folder = live.tmp / 'index_bars' / ('date=' + PRIOR)
    folder.mkdir(parents=True)
    for symbol, close in (('000001', 3500.0), ('399001', 10800.0),
                          ('399006', 2250.0), ('899050', 1180.0)):
        pq.write_table(pa.Table.from_pylist([dict(
            code=symbol, date=PRIOR, source='idx_bars_history', frequency='1d',
            close=close, time=PRIOR + ' 15:00:00')]), folder / (symbol + '-1d.parquet'))
    await te.live_index_points(DAY)
    await te.index_strip.close()
    rows = await te.index_strip_live(DAY)
    assert [r['code'] for r in rows] == ['000001', '399001', '399006', '899050']
    sh = rows[0]
    assert sh['live'] and sh['at'] == '10:00' and sh['prior'] == PRIOR
    assert sh['points']['10:00'] == round((3600 / 3500 - 1) * 100, 4)
    assert sh['last'] == 3600.0


def _bar(hm, close, day=DAY, **kw):
    row = dict(t=f'{day} {hm}:00', o=close, h=close + 1, l=close - 1, c=close,
               v=1000, a=1_000_000.0, pc=3500.0, sf=0)
    row.update(kw)
    return row


def _fives_response(bars, ok=True):
    return {'ok': ok, 'code': 0, 'data': bars, '_meta': {}}


async def test_on_demand_fives_fill_todays_baseline_once(live, monkeypatch):
    fetched = []

    async def chart_request(api, params, *, timeout, on_attempt, priority='standard'):
        fetched.append((api, dict(params)))
        assert api == 'idx_bars_history' and params['interval'] == '5' and params['lt'] == 48
        assert params['st'] == '20261214093000' and params['et'] == '20261214150000'
        assert priority == 'calibration'
        # Only bars already ended at 10:00 exist upstream right now.
        grid = [f'{h:02d}:{m:02d}' for h in (9,) for m in range(35, 60, 5)] + \
               [f'{h:02d}:{m:02d}' for h in (10, 11) for m in range(0, 60, 5) if not (h == 11 and m > 30)]
        grid = [hm for hm in grid if hm <= '10:00']
        price = {'000001.SH': 3600.0, '399001.SZ': 11000.0, '399006.SZ': 2300.0}[params['index_full']]
        return _fives_response([_bar(hm, price) for hm in grid])

    import app.services.workbench as wb
    monkeypatch.setattr(wb, 'liangmai', SimpleNamespace(call=wb.liangmai.call, chart_request=chart_request))
    await te.ensure_index_fives(DAY)
    assert [p['index_full'] for _, p in fetched] == ['000001.SH', '399001.SZ', '399006.SZ']  # BJ50 has no native 5m
    path = te.INDEX_DIR / ('date=' + DAY) / '000001-5m.parquet'
    rows = pq.ParquetFile(path).read().to_pylist()
    assert len(rows) == 6  # 09:35..10:00
    assert rows[0]['source'] == 'idx_bars_history' and rows[0]['frequency'] == '5m'
    assert rows[0]['volume_lots'] is None  # index lots are not unit-verified
    # Within the cooldown: no second transport even though the day is partial.
    await te.ensure_index_fives(DAY)
    assert len(fetched) == 3
    # Cooldown elapsed: the partial day extends.
    Clock.stamp += timedelta(seconds=121)
    await te.ensure_index_fives(DAY)
    assert len(fetched) == 6
    # A complete 48-bar warehouse day settles: no transport at all.
    Clock.stamp = datetime(2026, 12, 14, 15, 30, tzinfo=SH)
    folder = te.INDEX_DIR / ('date=' + DAY)
    for full, price in (('000001', 3600.0), ('399001', 11000.0), ('399006', 2300.0)):
        grid = [f'{h:02d}:{m:02d}' for h, ms in ((9, range(35, 60, 5)), (10, range(0, 60, 5)),
                (11, range(0, 31, 5)), (13, range(5, 60, 5)), (14, range(0, 60, 5))) for m in ms] + ['15:00']
        series = [dict(code=full, date=DAY, time=f'{DAY} {hm}:00', frequency='5m',
                       source='idx_bars_history', open=price, high=price, low=price,
                       close=price, volume_lots=None, amount_yuan=None) for hm in grid]
        pq.write_table(pa.Table.from_pylist(series), folder / (full + '-5m.parquet'))
    te._fives_state.clear()
    await te.ensure_index_fives(DAY)
    assert len(fetched) == 6


async def test_fives_reject_bad_receipts_and_cool_down(live, monkeypatch):
    fetched = []

    async def chart_request(api, params, **kw):
        fetched.append(params['index_full'])
        if params['index_full'] == '000001.SH':
            # Future bar, off-grid minute, conflicting duplicate, suspended: all refused.
            return _fives_response([_bar('10:05', 3600), _bar('09:37', 3600),
                                    _bar('09:35', 3600), _bar('09:35', 3601),
                                    _bar('09:40', 3600, sf=1, o=0, h=0, l=0, c=0)])
        if params['index_full'] == '399001.SZ':
            return _fives_response([], ok=False)
        raise RuntimeError('transport down')

    import app.services.workbench as wb
    monkeypatch.setattr(wb, 'liangmai', SimpleNamespace(call=wb.liangmai.call, chart_request=chart_request))
    await te.ensure_index_fives(DAY)
    assert len(fetched) == 3
    assert not (te.INDEX_DIR / ('date=' + DAY) / '000001-5m.parquet').exists()
    assert not (te.INDEX_DIR / ('date=' + DAY) / '399001-5m.parquet').exists()
    # Failures cool down; nothing hammers the gateway.
    await te.ensure_index_fives(DAY)
    assert len(fetched) == 3
    # A non-trading day never transports.
    Clock.stamp += timedelta(seconds=121)
    await te.ensure_index_fives('2026-12-13')
    assert len(fetched) == 3


async def test_strip_serves_full_day_curve_after_fives_backfill(live, monkeypatch):
    async def no_public(symbol, datalen=250):
        return []
    monkeypatch.setattr(te, '_sina_index_minutes', no_public)
    monkeypatch.setattr(te, '_sina_state', {})
    folder = live.tmp / 'index_bars' / ('date=' + PRIOR)
    folder.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([dict(
        code='000001', date=PRIOR, source='idx_bars_history', frequency='1d',
        close=3500.0, time=PRIOR + ' 15:00:00')]), folder / '000001-1d.parquet')
    Clock.stamp = datetime(2026, 12, 14, 15, 30, tzinfo=SH)

    async def chart_request(api, params, **kw):
        price = {'000001.SH': 3600.0, '399001.SZ': 11000.0, '399006.SZ': 2300.0}[params['index_full']]
        grid = [f'{h:02d}:{m:02d}' for h, ms in ((9, range(35, 60, 5)), (10, range(0, 60, 5)),
                (11, range(0, 31, 5)), (13, range(5, 60, 5)), (14, range(0, 60, 5))) for m in ms] + ['15:00']
        return _fives_response([_bar(hm, price) for hm in grid])

    import app.services.workbench as wb
    monkeypatch.setattr(wb, 'liangmai', SimpleNamespace(call=wb.liangmai.call, chart_request=chart_request))
    rows = await te.index_strip_live(DAY)
    sh = next(r for r in rows if r['code'] == '000001')
    assert len(sh['points']) == 48 and sh['at'] == '15:00'
    assert sh['points']['09:35'] == round((3600 / 3500 - 1) * 100, 4)
    assert sh['prior'] == PRIOR


# ---- Public Sina 1m fallback leg (vendor native index 1m is upstream-500) ----

def _sina_row(hm, close, day=DAY):
    return dict(day=f'{day} {hm}:00', open=str(close), high=str(close),
                low=str(close), close=str(close), volume='1000', amount='1000000')


@pytest.fixture
def sina(monkeypatch):
    """Deterministic public transport: right-labelled bars 09:31..10:00."""
    fetched = []

    async def fake(symbol, datalen=250):
        fetched.append(symbol)
        if symbol == 'sh000001':
            grid = [f'09:{m:02d}' for m in range(31, 60)] + ['10:00']
            return [_sina_row(hm, 3570 + int(hm[3:]) + (60 if hm.startswith('10') else 0))
                    for hm in grid]
        return []

    monkeypatch.setattr(te, '_sina_index_minutes', fake)
    monkeypatch.setattr(te, '_sina_state', {})
    return fetched


async def test_sina_backfill_fills_holes_with_right_labels(live, sina):
    # Vendor receipt at 10:00 exists; public bars are right-labelled.
    await te.live_index_points(DAY)
    added = await te.sina_index_backfill(DAY)
    points = te._live_points['000001']['points']
    assert added == 29  # 09:31..09:59; the 10:00 vendor point is never overwritten
    assert points['09:31'] == 3601.0 and points['09:59'] == 3629.0
    assert points['10:00'] == 3600.0  # vendor receipt wins over public 3630
    assert sina == ['sh000001', 'sz399001', 'sz399006', 'bj899050']
    saved = json.loads((te.LIVE_DIR / (DAY + '.json')).read_bytes())
    assert saved['000001']['09:31'] == 3601.0

async def test_sina_backfill_rate_limited_and_day_bound(live, sina):
    await te.sina_index_backfill(DAY)
    assert len(sina) == 4
    # Within the same minute: no second public transport.
    await te.sina_index_backfill(DAY)
    assert len(sina) == 4
    # Another day never inherits the tape or transports.
    assert await te.sina_index_backfill('2026-12-15') == 0
    assert len(sina) == 4
    # Next minute: one more pass allowed.
    Clock.stamp += timedelta(seconds=60)
    await te.sina_index_backfill(DAY)
    assert len(sina) == 8


async def test_sina_backfill_never_dates_future_minutes(live, sina, monkeypatch):
    async def future(symbol, datalen=250):
        # Bars beyond the local clock must be refused even if published early.
        return [_sina_row('09:59', 3600), _sina_row('10:05', 3700)]
    monkeypatch.setattr(te, '_sina_index_minutes', future)
    monkeypatch.setattr(te, '_sina_state', {})
    Clock.stamp = datetime(2026, 12, 14, 10, 0, 30, tzinfo=SH)
    await te.sina_index_backfill(DAY)
    points = te._live_points.get('000001', {}).get('points', {})
    assert points.get('09:59') == 3600.0 and '10:05' not in points


async def test_strip_labels_public_source(live, sina):
    folder = live.tmp / 'index_bars' / ('date=' + PRIOR)
    folder.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([dict(
        code='000001', date=PRIOR, source='idx_bars_history', frequency='1d',
        close=3500.0, time=PRIOR + ' 15:00:00')]), folder / '000001-1d.parquet')
    await te.live_index_points(DAY)
    await te.sina_index_backfill(DAY)
    await te.live_index_points.close()  # the tape cache must not predate the backfill
    await te.index_strip.close()
    rows = await te.index_strip_live(DAY)
    sh = next(r for r in rows if r['code'] == '000001')
    assert 'sina_public_1m' in sh['source']
    assert sh['points']['09:31'] is not None and sh['at'] == '10:00'


async def test_bj50_strip_uses_public_daily_base(live, sina, monkeypatch):
    # No vendor 1d parquet exists for BJ50; the public daily close is the base.
    async def base(symbol, prior):
        assert symbol == '899050' and prior == PRIOR
        return 810.757
    monkeypatch.setattr(te, 'sina_index_base', base)

    async def bj_minutes(symbol, datalen=250):
        if symbol == 'bj899050':
            return [_sina_row('09:31', 815.0), _sina_row('09:32', 816.0)]
        return []
    monkeypatch.setattr(te, '_sina_index_minutes', bj_minutes)
    await te.sina_index_backfill(DAY)
    await te.live_index_points.close()
    await te.index_strip.close()
    rows = await te.index_strip_live(DAY)
    bj = next(r for r in rows if r['code'] == '899050')
    assert bj['points']['09:31'] == round((815.0 / 810.757 - 1) * 100, 4)
    # The vendor realtime batch at 10:00 also feeds BJ50; it stays the latest.
    assert bj['at'] == '10:00' and 'sina_public_1m' in bj['source']


async def test_sina_base_reads_exact_prior_daily_close(monkeypatch):
    class Resp:
        text = 'var _=([{"day":"2026-12-10","close":"823.758"},{"day":"2026-12-11","close":"810.757"}]);'
        def raise_for_status(self):
            pass
    class Client:
        def __init__(self, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def get(self, url, headers=None):
            assert 'scale=240' in url
            return Resp()
    monkeypatch.setattr(te.httpx, 'AsyncClient', Client)
    assert await te.sina_index_base('899050', PRIOR) == 810.757
    assert await te.sina_index_base('899050', '2026-12-09') is None  # never substitutes
