"""The chart's counter leg must have its own complete, visible Youzi evidence."""
from contextlib import closing
from datetime import datetime, timedelta
import sqlite3

import pytest

from app.chart_feed import snapshot_curve as curve
from app.services.data_evidence import SH

DAY = '2026-12-21'
CODE = '000959'
START = datetime(2026, 12, 21, 14, 25, tzinfo=SH)
END = START + timedelta(minutes=5)
MIN = timedelta(minutes=1)


def packet(t, **changes):
    return dict(dict(dm=CODE, src='youzi', t=t.isoformat(), p=10.0, yc=9.9,
                     v=300_000, amt=300_000_000), **changes)


def six_receipts(step=7):
    for i in range(6):
        stamp = START + (i-1)*MIN + timedelta(seconds=20)
        received = stamp + timedelta(seconds=28)
        row = packet(stamp, v=300_000+i*step, amt=300_000_000+i*step*1000)
        assert curve.index_receipt(DAY, i+1, received, [row]) == 1
    return curve.read(CODE, END)


def test_uses_six_receipts_and_excludes_unseen_last_sample():
    dots = six_receipts()
    assert dots['14:24']['counter_lots'] == 300_000
    assert dots['14:29']['counter_yuan'] == 300_035_000
    assert dots['14:29']['volume_lots'] is None  # cumulative quantity is not a bar
    result = curve.turnover(dots, START, END)
    assert (result['v'], result['amount']) == (35, 35_000)
    early = curve.read(CODE, END - timedelta(seconds=13))
    assert '14:29' not in early and curve.turnover(early, START, END) is None
    for key in dots:
        assert curve.turnover({k:r for k,r in dots.items() if k != key}, START, END) is None
    assert curve.index_receipt(DAY, 6, END, [packet(END-timedelta(seconds=5))]) == 0
    assert curve.read(CODE, END) == dots


@pytest.mark.parametrize('change', [
    {'code':'600519'}, {'date':'2026-12-18'}, {'previous_close':10.1},
    {'previous_close':None}, {'counter_lots':None}, {'counter_yuan':None},
    {'counter_lots':299_999}, {'counter_yuan':299_999_999},
])
def test_no_cross_identity_or_counter_reset_even_with_valid_endpoints(change):
    dots = six_receipts()
    dots['14:26'].update(change)
    assert curve.turnover(dots, START, END) is None


def test_flat_counters_require_flat_amount():
    dots = six_receipts(step=0)
    result = curve.turnover(dots, START, END)
    assert (result['v'], result['amount']) == (0, 0)
    dots['14:29']['counter_yuan'] += 1_000
    assert curve.turnover(dots, START, END) is None


@pytest.mark.parametrize('second,lag,change', [
    (5, 91, {}), (45, 75, {}), (20, 18, {'amt':None}),
    (20, 18, {'v':-2}), (20, 18, {'v':30}), (20, 18, {'amt':'nan'}),
])
def test_no_counter_for_stale_out_of_unit_or_missing_amount(second, lag, change):
    src = START + timedelta(seconds=second)
    seen = src + timedelta(seconds=lag)
    curve.index_receipt(DAY, 9, seen, [packet(src, **change)])
    row = curve.read(CODE, seen).get('14:25', {})
    assert row.get('counter_lots') is None and row.get('counter_yuan') is None


def test_legacy_prices_stay_readable_without_retroactive_counters():
    path = curve.path_for(DAY)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE receipt(id INTEGER PRIMARY KEY,received TEXT,n INTEGER)')
        db.execute('CREATE TABLE dot(code TEXT,id INTEGER,src TEXT,p REAL,pc REAL,PRIMARY KEY(code,id)) WITHOUT ROWID')
        db.execute('INSERT INTO receipt VALUES(1,?,1)',(START.isoformat(timespec='microseconds'),))
        db.execute('INSERT INTO dot VALUES(?,1,?,10,9.9)', (CODE,(START-MIN).isoformat()))
    old = curve.read(CODE, START)['14:24']
    assert old['close'] == 10 and old.get('counter_lots') is None
    assert curve.index_receipt(DAY, 1, START, [packet(START-MIN)]) == 0
    assert curve.index_receipt(DAY, 2, START+MIN, [packet(START)]) == 1
    combined = curve.read(CODE, START+MIN)
    assert combined['14:24'].get('counter_lots') is None
    assert combined['14:25']['counter_lots'] == 300_000
    assert curve.turnover(combined, START, START+MIN) is None


def test_exactly_ninety_seconds_still_allowed_before_minute_deadline():
    stamp = START + timedelta(seconds=29)
    received = stamp + timedelta(seconds=90)
    assert curve.index_receipt(DAY, 27, received, [packet(stamp)]) == 1
    dots = curve.read(CODE, received)
    assert list(dots) == ['14:25']
    assert dots['14:25']['counter_lots'] == 300_000
    assert dots['14:25']['counter_yuan'] == 300_000_000
    assert '14:25' not in curve.read(CODE, received-timedelta(microseconds=1))


def test_latest_price_is_independent_of_rounded_lots_and_native_wins():
    from app.chart_feed.market_minutes import sample_counter_volumes
    from app.services.period_sources import _chart_counters
    dots=six_receipts()
    # LM shows 30.00 万手 at every tick, masking all 35 new lots.
    samples={hm:dict(p,source='market_snapshot_all',close=10.02,_cum_volume=30,
                     cumulative_amount_yuan=p['counter_yuan']) for hm,p in dots.items()}
    sample_counter_volumes(samples,dots)
    assert all(p['volume_lots']==7 and p['amount_yuan']==7000 and p['close']==10.02
               for hm,p in samples.items() if hm!='14:24')
    end=END.strftime('%Y-%m-%d %H:%M:%S')
    bar=dict(complete=True,v=None,a=None,c=10.02,price_kind='sampled_quote_ohlc',
             volume_basis='sampled_counter',observed_at=END.isoformat())
    for excluded in (dict(bar,complete=False),dict(bar,volume_basis='native_lots'),dict(bar,pc=7)):
        _chart_counters({end:excluded},dots)
        assert excluded['v'] is None
    _chart_counters({end:bar},dots)
    assert (bar['v'],bar['a'],bar['c'])==(35,35000,10.02)
    assert bar['counter_source']==curve.API and bar['observed_at']==END.isoformat()


def test_old_receipt_reindexed_after_minute_never_supplies_counters():
    curve.index_receipt(DAY,1,START,[packet(START)],indexed_at=END)
    assert 'counter_lots' not in curve.read(CODE,END)['14:25']
