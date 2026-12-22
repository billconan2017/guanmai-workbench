"""Small receipt fixtures only. Never open the trading database here."""
from copy import deepcopy
from datetime import datetime
import json

import pytest

from app.services import order_ledger
from app.services import trade_attribution as ta


FRI, MON, TUE, WED = DAYS = ('2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09')
NOW = datetime(2026, 12, 11, 18, tzinfo=ta.SH)


def clock(day, hm):
    return f'{day}T{hm}:00+08:00'


@pytest.fixture
def records():
    # Add on Monday, sell only 500 shares Tuesday, pay the exact remainder Wednesday.
    orders = []
    for d, side, shares, price, fees, cash, pnl in [
        (FRI, 'buy', 1000, 10, 10, 89990, None),
        (MON, 'buy', 100, 12, 2, 88788, None),
        (TUE, 'sell', 500, 14, 7, 95781, 1896.64),
        (WED, 'sell', 600, 11, 6, 102375, 478.36),
    ]:
        orders.append(dict(position_id='11', side=side, code='000555', name='样本',
                           at=clock(d, '10:03'), quote_at=clock(d, '10:02'), reason=f'成交{d}',
                           price=price, shares=shares, fees=fees, cash_after=cash, pnl=pnl))
    orders[0].update(signal_id=11, evidence=dict(
        gate=dict(at=clock(FRI, '10:01'), setup_name='平台突破',
                  bar=dict(t=clock(FRI, '10:00'), c=9.9, observed_at=clock(FRI, '10:01'))),
        sector=dict(at=clock(FRI, '09:59'), sector_count=3, seal_rate=64),
        market=dict(snapshot_updated_at=clock(FRI, '09:59'), breadth_pct=46.8)))
    orders[1]['signal_id'] = 12
    for order in orders:
        order.setdefault('evidence', {})['quote'] = dict(t=order['quote_at'], p=order['price'], v=50000)
    history = []
    for d, cash, value, mark, gain in [
        (FRI, 89990, 11000, 11, 990),
        (MON, 88788, 13200, 12, 998),
        (TUE, 95781, 7800, 13, 1593),
        (WED, 102375, 0, None, -1206),
    ]:
        marks = {'000555': dict(price=mark, quote_at=clock(d, '15:00'), checked_at=clock(d, '15:02'))}
        history.append(dict(day=d, asof=clock(d, '15:10'), cash=cash, market_value=value,
                            equity=cash+value, daily_pnl=gain, valuation_checks={'15:00': marks}))
    account = dict(rules=dict(initial_cash=100000), orders=orders, open_day=WED, gates={},
                   positions=[dict(id=11, code='000555', closed_at=clock(WED, '10:03'),
                                   shares=600, mark=11, mark_at=clock(WED, '10:02'))])
    signals = {'11': dict(code='000555', created_at=clock(FRI, '09:35'), strategy='s1',
                          evidence=dict(origin='prospective', row={'industry':'行业 A'}))}
    signals['12'] = dict(code='000555', created_at=clock(MON, '09:35'), strategy='s1')
    ledger = {r['order_id']: r for i, o in enumerate(orders) if (r := order_ledger.ledger_row(o, i))}
    return dict(account=account, history=history, sessions=set(DAYS), signals=signals,
                ledger=ledger, reviews=[], now=NOW)


def calculate(day, records):
    rows = {k:v for k, v in records['ledger'].items() if v['trade_date'] <= day}
    return ta._calculate(day, **{**records, 'ledger': rows})


def test_closed_cycle_and_ledger(records):
    before = deepcopy(records)
    d = calculate(WED, records)
    assert records == before
    assert d['status'] == 'ready' and d['gaps'] == []
    assert d['ledger'] == dict(consistent=True, rows=4, matched=4)
    total = d['total']
    assert (total['gross'], total['fees'], total['net'], total['difference']) == (2400, 25, 2375, 0)
    assert (total['closed'], total['fills'], total['wins'], total['win_rate']) == (1, 4, 1, 100)
    assert total['equity'] == 102375 and total['unrealized'] == 0
    p, = d['positions']
    assert p['exit_reason'] == '成交' + WED
    assert p['holding_days'] == 3 and p['industry'] == '行业 A'
    assert p['shares'] == 0 and p['mark'] is None
    assert [f['action'] for f in p['fills']] == ['open', 'add', 'reduce', 'close']
    assert [f['shares_after'] for f in p['fills']] == [1000, 1100, 600, 0]
    assert [f['sellable_before'] for f in p['fills']] == [0, 1000, 1100, 600]
    assert d['execution']['fresh_quotes'] == 4 and d['execution']['max_quote_age_seconds'] == 60
    assert d['execution']['matched_signals'] == 2 and not d['execution']['duplicate_signals']
    assert d['execution']['trigger_prices'] == 1 and d['execution']['order_prices'] == 0
    assert [f['cost_after'] for f in p['fills']] == [10010, 11212, 6115.64, 0]
    assert [f['cost_basis'] for f in p['fills']] == [None, None, 5096.36, 6115.64]
    assert d['daily']['net'] == -1206 and d['daily']['realized'] == 478.36
    assert d['daily']['unrealized'] == -1684.36
    assert d['series'][-1]['net'] == p['daily_net']
    assert sum(r['net'] for r in d['series']) == total['net']
    for field, label in [('groups', '前晚观察'), ('holding', '3 日'), ('setups', '平台突破'),
                         ('stocks', '000555'), ('exits', '成交' + WED)]:
        assert d[field][0]['net'] == 2375 and d[field][0]['label'] == label
    first = p['fills'][0]
    assert first['price_delta'] == .1 and first['trigger_price'] == 9.9
    assert first['ledger_matched'] and first['signal_matched']
    assert first['cash_delta'] == -10010 and first['cash_before'] == 100000
    assert first['order_price'] is None and first['quote_at'] == clock(FRI, '10:02')
    assert first['breadth_pct'] == 46.8 and first['sector_count'] == 3 and first['seal_rate'] == 64


def test_partial_sale_and_as_of(records):
    d = calculate(TUE, records)
    assert d['status'] == 'ready' and WED not in json.dumps(d)
    p, = d['positions']
    assert (p['holding_days'], p['shares'], p['cost'], p['mark']) == (2, 600, 6115.64, 13)
    assert p['exit_reason'] is None and d['exits'] == []
    assert d['total']['closed'] == 0 and d['total']['win_rate'] is None
    assert p['realized'] == 1896.64 and p['unrealized'] == 1684.36
    assert d['total']['net'] == p['net'] == 3581
    assert d['daily']['unrealized'] == -303.64 and d['daily']['net'] == 1593
    friday = calculate(FRI, records)
    assert friday['positions'][0]['holding_days'] == 0 and friday['total']['net'] == 990


def test_absent_prices_never_replaced_by_later_marks(records):
    records['history'][2]['valuation_checks']['15:00']['000555']['checked_at'] = clock(WED, '09:31')
    d = calculate(TUE, records)
    assert d['status'] == 'partial' and d['gaps']
    assert d['total']['market_value'] == 7800
    p, = d['positions']
    assert p['mark'] is None and p['net'] is None and p['daily_net'] is None
    assert d['groups'][0]['net'] is None
    # Wednesday close is real, but the Tuesday mark is still unverified.
    d = calculate(WED, records)
    assert d['positions'][0]['net'] == 2375 and d['positions'][0]['daily_net'] is None


def test_future_trigger_and_metadata_are_not_emitted(records):
    ev = records['account']['orders'][0]['evidence']
    ev['gate']['bar']['observed_at'] = clock(FRI, '10:05')
    ev['market']['snapshot_updated_at'] = clock(MON, '09:30')
    ev['sector']['at'] = clock(MON, '09:30')
    records['signals']['11']['created_at'] = clock(FRI, '10:04')
    d = calculate(FRI, records)
    p, = d['positions']
    assert p['strategy'] is None and p['industry'] is None
    f, = p['fills']
    assert all(f[k] is None for k in ('trigger_price', 'trigger_at', 'price_delta', 'sector_count', 'breadth_pct'))


@pytest.mark.parametrize('issue', ['missing', 'wrong_key', 'wrong_quantity', 'wrong_fee'])
def test_ledger_discrepancies_are_not_silently_deduplicated(records, issue):
    ledger = records['ledger']
    key = next(iter(ledger))
    if issue == 'missing':
        del ledger[key]
    elif issue == 'wrong_key':
        ledger['unrelated'] = ledger.pop(key)
    elif issue == 'wrong_quantity':
        ledger[key]['filled_qty'] += 1
    else:
        ledger[key]['remark'] = json.dumps(dict(fees=0, cash_after=89990))
    d = calculate(FRI, records)
    assert d['status'] == 'partial' and not d['ledger']['consistent']
    assert d['ledger']['matched'] == 0 and d['total']['net'] == 990


def test_wrong_shares_and_missing_settlement_are_not_silent(records):
    records['account']['orders'][2]['shares'] = 1200
    assert calculate(TUE, records)['status'] == 'missing'
    assert calculate('2026-12-06', records)['status'] == 'missing'
    records['history'].pop(0)
    assert calculate(MON, records)['status'] == 'missing'


def test_missing_calendar_and_cash_mismatch(records):
    records['sessions'].discard(FRI)
    records['history'][1]['cash'] += 1
    d = calculate(MON, records)
    assert d['status'] == 'partial' and len(d['gaps']) >= 2
    assert d['positions'][0]['holding_days'] is None


def test_blocked_sell_uses_inspections_and_buys_use_signals(records):
    snapshots = records['history']
    bought = dict(code='000555', signal_id=11, state='waiting')
    expired = dict(code='000888', signal_id=22, state='waiting')
    blocked = dict(code='000555', state='blocked', reason='低位无成交')
    snapshots[0]['decisions'] = [expired, bought]
    records['reviews'] = [
        dict(asof=clock(FRI, '11:12'), decisions=[dict(expired, signal_issue='missing_bars',
             reason='采样不足'), bought, blocked]),
        dict(asof=clock(FRI, '11:25'), decisions=[blocked]),
        dict(asof=clock(MON, '11:00'), decisions=[dict(expired, signal_issue='not_strong',
             reason='下一个交易日'), blocked]),
    ]
    rows = calculate(FRI, records)['obstacles']
    assert [(r['side'], r['reason'], r['count']) for r in rows] == [
        ('sell', '低位无成交', 2), ('buy', '采样不足', 1)]
    assert rows[0]['codes'] == ['000555'] and rows[1]['kind'] == 'data_gap'


async def test_future_report_short_circuits_without_opening_database(monkeypatch):
    monkeypatch.setattr(ta, 'engine', None)
    assert (await ta.report('2999-01-01'))['status'] == 'missing'

def test_model_order_and_trigger_prices_kept_distinct(records):
    first = records['account']['orders'][0]
    first['order_price'] = 10.01
    first['evidence']['quote']['t'] = first['quote_at'] = clock(FRI, '09:59')
    d = calculate(FRI, records)
    f, = d['positions'][0]['fills']
    assert (f['price_delta'], f['order_delta'], f['quote_age_seconds']) == (.10, -.01, 240)
    assert d['status'] == 'partial' and d['execution']['stale_quotes'] == 1
    assert d['execution']['fresh_quotes'] == 0 and d['execution']['order_prices'] == 1


def test_distinct_fill_keys_do_not_conceal_duplicate_signal(records):
    add = records['account']['orders'][1]
    add['signal_id'] = 11
    row = order_ledger.ledger_row(add, 1)
    records['ledger'][row['order_id']] = row
    d = calculate(MON, records)
    assert d['ledger']['consistent'] and d['execution']['duplicate_signals'] == ['11']
    assert d['execution']['matched_signals'] == 1 and d['status'] == 'partial'
    assert d['total']['fills'] == 2  # report both real receipts without repairing history
    assert not calculate(FRI, records)['execution']['duplicate_signals']


def test_post_exit_offsets_use_calendar_not_row_index(monkeypatch, records):
    d = calculate(WED, records)
    before = deepcopy(d)
    calendar = [*DAYS, '2026-12-10', '2026-12-11', '2026-12-14', '2026-12-15',
                '2026-12-16', '2026-12-17', '2026-12-18', '2026-12-21', '2026-12-22', '2026-12-23']
    bars = [dict(t=WED, c=10), dict(t='2026-12-11', c=10.15), dict(t='2026-12-14', c=12),
            dict(t='2026-12-16', c=9), dict(t='2026-12-23', c=13)]
    reads = []

    def prices(code, cutoff):
        reads.append((code, cutoff))
        return (bars, 'backfilled'), {'suspended': {'2026-12-14'}}

    monkeypatch.setattr(ta, '_unified', prices)
    now = datetime(2026, 12, 28, tzinfo=ta.SH)
    ta._follow_up(d['positions'], calendar, '2026-12-16', now)
    assert reads == [('000555', '2026-12-17')]
    assert d['positions'][0].pop('follow_up') == [
        dict(offset=1, day='2026-12-10', change_pct=None, status='missing'),
        dict(offset=2, day='2026-12-11', change_pct=1.5, status='ready'),
        dict(offset=3, day='2026-12-14', change_pct=None, status='missing'),
        dict(offset=5, day='2026-12-16', change_pct=-10, status='ready'),
        dict(offset=10, day=None, change_pct=None, status='pending'),
    ]
    assert d == before
    ta._follow_up(d['positions'], calendar, '2026-12-23', now)
    assert d['positions'][0]['follow_up'][-1]['change_pct'] == 30


def test_no_unclosed_day_or_unclosed_position_in_follow_up(monkeypatch, records):
    monkeypatch.setattr(ta, '_unified', lambda *_: pytest.fail('no mature comparisons'))
    opened, = calculate(TUE, records)['positions']
    closed, = calculate(WED, records)['positions']
    now = datetime(2026, 12, 10, 14, 59, tzinfo=ta.SH)
    ta._follow_up([opened, closed], [*DAYS, '2026-12-10'], '2026-12-10', now)
    assert opened['follow_up'] == []
    assert len(closed['follow_up']) == 5
    assert all(f['status'] == 'pending' and f['day'] is None for f in closed['follow_up'])


def test_post_exit_unavailable_warehouse_keeps_fill_evidence(monkeypatch, records):
    def broken(*_):
        raise OSError('unavailable')
    monkeypatch.setattr(ta, '_unified', broken)
    d = calculate(WED, records)
    ta._follow_up(d['positions'], [*DAYS, '2026-12-10'], '2026-12-10', NOW)
    p = d['positions'][0]
    assert p['follow_up'][0]['status'] == 'missing'
    assert p['follow_up'][0]['change_pct'] is None and p['net'] == 2375
