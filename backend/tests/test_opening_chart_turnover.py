"""Opening five-minute counters are receipt-bound and chart-only."""
from datetime import timedelta

import pytest

from app.chart_feed import snapshot_curve as curve
from app.services.data_evidence import quote_time
from app.services.period_sources import _chart_counters


DAY = '2026-12-22'
CODE = '000959'
START = quote_time(DAY+' 09:30:00')
END = START+timedelta(minutes=5)
RECEIPT = START-timedelta(minutes=3)


def index_anchor(*, received=RECEIPT, indexed=START, duplicate=False, **change):
    row = dict(code=CODE, uptime=DAY+' 09:25:30', price=10, open=10,
               prev_close=9.9, volume=201, amount=201_000)
    row.update(change)
    return curve.index_opening(DAY, 1, received, {'rows':[row]*(2 if duplicate else 1)}, indexed_at=indexed)


def sample(*, gap=None, flat=False, reset=False):
    for i in range(5):
        if i == gap:
            continue
        t = START+timedelta(minutes=i, seconds=24)
        n = 201 if flat else 200 if reset and i == 1 else 202+i
        row = dict(dm=CODE, t=t.isoformat(), src='youzi', p=10, yc=9.9, v=n, amt=1000*n)
        curve.index_receipt(DAY, 2+i, t+timedelta(seconds=4), [row])
    return curve.read(CODE, END)


def test_uses_confirmed_auction_only_as_baseline_and_subtracts_its_execution():
    assert index_anchor() == 1
    assert index_anchor() == 0
    assert curve.read(CODE, START) == {}
    dots = sample()
    assert list(dots) == ['09:30', '09:31', '09:32', '09:33', '09:34']
    bar = dict(complete=True, volume_basis='sampled_counter', price_kind='sampled_quote_ohlc',
               v=None, a=None, c=10, observed_at=END.isoformat())
    key = END.isoformat()
    for invalid in (dict(bar, missing_minutes=['09:31']), dict(bar, volume_basis='native_lots')):
        _chart_counters({key:invalid}, dots)
        assert invalid['v'] is None
    _chart_counters({key:bar}, dots)
    assert (bar['v'], bar['a'], bar['c']) == (5, 5000, 10)
    assert bar['counter_scope'] == 'continuous_excluding_opening_auction'
    assert bar['counter_anchor_source'] == curve.OPENING_API
    assert quote_time(bar['counter_anchor_received']) == RECEIPT
    assert quote_time(bar['counter_from']) == quote_time(DAY+' 09:25:30')
    assert curve.turnover(dots, START, START+timedelta(minutes=1)) is None


@pytest.mark.parametrize('bad', [
    dict(duplicate=True), dict(uptime=DAY+' 09:24:59'), dict(uptime=DAY+' 09:26:00'),
    dict(uptime='2026-12-21 09:25:00'), dict(received=START),
    dict(received=START-timedelta(minutes=5)), dict(indexed=END+timedelta(minutes=1)),
    dict(indexed=RECEIPT-timedelta(seconds=1)), dict(open=9.8), dict(volume=2.01),
    dict(amount=200_000), dict(volume=0, amount=0), dict(amount=None),
])
def test_no_late_archive_or_invalid_price_volume_or_clock(bad):
    assert index_anchor(**bad) == 0
    assert curve.turnover(sample(), START, END) is None


@pytest.mark.parametrize('bad', [dict(code='600519'), dict(prev_close=9.6)])
def test_no_cross_identity(bad):
    assert index_anchor(**bad) == 1
    assert curve.turnover(sample(), START, END) is None


@pytest.mark.parametrize('changes', [dict(gap=i) for i in range(5)]+[dict(flat=True),dict(reset=True)])
def test_requires_five_current_receipts_and_positive_turnover(changes):
    assert index_anchor() == 1
    assert curve.turnover(sample(**changes), START, END) is None


def test_receipt_cannot_be_used_before_index_clock():
    then = END+timedelta(seconds=15)
    assert index_anchor(indexed=then) == 1
    assert curve.turnover(sample(), START, END) is None
    r = curve.turnover(curve.read(CODE, then), START, END)
    assert quote_time(r['counter_seen']) == then


@pytest.mark.asyncio
async def test_refresh_indexes_local_auction_automatically_only_within_opening_window(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import Mock
    import json

    sample()
    queries = []
    row = dict(code=CODE, uptime=DAY+' 09:25:30', price=10, open=10,
               prev_close=9.9, volume=201, amount=201_000)

    class Local:
        @asynccontextmanager
        async def connect(self):
            yield self

        async def execute(self, stmt, params):
            ret = Mock()
            assert str(stmt).strip().startswith('SELECT ')
            if params['api'] == curve.API:
                ret.scalars().all.return_value = []
            else:
                assert params['api'] == curve.OPENING_API
                assert params['first'] == START-timedelta(minutes=5)
                assert params['opening'] == START
                queries.append(params)
                ret.first.return_value = (1, RECEIPT, None if 1 in params['done'] else json.dumps({'rows':[row]}))
            return ret

    clock = Mock()
    monkeypatch.setattr(curve, 'datetime', clock)
    monkeypatch.setattr(curve, 'engine', Local())
    await curve.refresh(RECEIPT)
    await curve.refresh(END+timedelta(minutes=1))
    assert not queries
    clock.now.return_value = END+timedelta(minutes=1)
    await curve.refresh(END)  # queue held past the deadline
    assert 1 not in curve.stored_ids(DAY)
    clock.now.return_value = END
    assert await curve.refresh(END) == 0  # no new quote point
    assert await curve.refresh(END) == 0
    assert 1 in queries[-1]['done']
    assert curve.turnover(curve.read(CODE, END), START, END)['v'] == 5


@pytest.mark.asyncio
async def test_chart_response_marks_auction_scope_and_does_not_change_original_bucket(monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import period_sources as periods

    index_anchor()
    sample()
    base = dict(t=DAY+' 09:35:00', complete=True, volume_basis='sampled_counter',
                quality='ok', source='wb_market_minute', missing_minutes=[],
                v=None, amount=None, c=10, o=10, h=10, l=10, observed_at=END.isoformat())
    monkeypatch.setattr(periods, 'local_native_fives', lambda *_: {})
    monkeypatch.setattr(periods.minute_bars, 'bars5', AsyncMock(return_value=[base]))
    monkeypatch.setattr(periods.local_minutes, 'local_bars', lambda *_: ([], []))
    monkeypatch.setattr(periods.local_minutes, '_archive', AsyncMock(return_value=[]))
    body = await periods._five_day(CODE, DAY, END, END)
    bar, = body['items']
    assert (bar['v'], bar['a'], bar['counter_scope']) == (5, 5000, 'continuous_excluding_opening_auction')
    assert base['v'] is None and base['amount'] is None and 'counter_scope' not in base
