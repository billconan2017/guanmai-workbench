"""No scheduler, database, live API or broker is used by these tests."""
from datetime import datetime, timedelta
import json

import pytest

from app.services import paper_account
from app.services.data_evidence import SH
from app.shadow import ledger as book


DAYS = ['2026-12-11', '2026-12-14', '2026-12-15', '2026-12-16', '2026-12-17',
        '2026-12-18', '2026-12-21', '2026-12-22']
A, B = '000530', '600198'
DUAL, RECLAIM, LEADER = book.STRATEGIES


def at(i, hm='10:00:05'):
    return datetime.fromisoformat(DAYS[i] + 'T' + hm).replace(tzinfo=SH)


def limits(i, base=10.0):
    return dict(t=DAYS[i], h=round(base*1.1, 2), l=round(base*.9, 2), base=base,
                observed_at=at(i, '09:29').isoformat(), source='test')


def signal(i=0, code=A, rank=1, price=10.1, strategy=DUAL, minute='10:00'):
    q = at(i, minute)
    return dict(day=DAYS[i], id=f'{DAYS[i]}-{code}-{strategy}', code=code, name='测试股',
                strategy=strategy, rank=rank, lots=2000, price=price,
                quote=q.isoformat(), received=(q+timedelta(seconds=1)).isoformat(),
                at=(q+timedelta(seconds=2)).isoformat(),
                limits=limits(i, round(price/1.01, 2)),
                trigger=dict(signal_at=(q-timedelta(seconds=54)).isoformat(), reference=price))


def packet(i, price, base=10, *, code=A, hm='10:00:03', stop=True):
    t = at(i, hm)
    q = dict(code=code, t=t.isoformat(), p=price, v=1000, o=base,
             l=min(base, price), h=max(base, price), yc=base, pc=100*(price/base-1))
    return {code: dict(quote=q, received_at=t.isoformat(),
                       limits=[limits(i, base)] if stop else [])}


def run(state, i, signals=(), packets=None, **kwargs):
    return book.advance(state, at(i), DAYS, signals, packets, **kwargs)


def close(state, i, price, base, code=A):
    return book.advance(state, at(i, '15:02:01'), DAYS,
                        packets=packet(i, price, base, code=code, hm='15:00'), settle=True)


def test_first_executable_then_rank_and_only_one_spend():
    events = [signal(0, B, 2), signal(), signal(0, A, 1, strategy=RECLAIM)]
    old = book.initial()
    s, day = run(old, 0, events)
    assert old == book.initial()
    assert s == run(old, 0, reversed(events))[0]
    assert len(day['orders']) == 1 and day['orders'][0]['code'] == A
    assert book.held_codes(s) == [A]
    assert sum(r['triggered'] for r in day['strategies']) == 3
    assert sum(r['buys'] for r in day['strategies']) == 1
    assert all(r['win_rate'] is None and r['closed_pnl'] is None for r in day['strategies'])
    assert s['cash'] == round(10000 - 9090 - paper_account.costs(9090, 'buy', s['rules']), 2)
    clone = json.loads(json.dumps(s, allow_nan=False))
    again, report = run(clone, 0, events)
    assert again['orders'] == s['orders'] and len(report['decisions']) == 3
    assert again['cash'] == s['cash'] and report['strategies'] == day['strategies']
    day['orders'][0]['shares'] = -1
    assert s['orders'][0]['shares'] == 900


def test_later_signal_cannot_preempt_and_unaffordable_one_skips():
    first = signal(0, B, 2, minute='09:59')
    alt = signal(0, A, 1, minute='10:00')
    s, _ = book.advance(book.initial(), at(0, '09:59:05'), DAYS, [first])
    s, _ = run(s, 0, [alt, first])
    assert book.held_codes(s) == [B]
    for top in (signal(price=101), dict(signal(), lots=899)):
        state, _ = run(book.initial(), 0, [top, signal(0, B, 2)])
        assert book.held_codes(state) == [B]


@pytest.mark.parametrize('field,value', [
    ('quote', at(0, '09:59:00').isoformat()), ('at', at(0, '10:00:06').isoformat()),
    ('received', at(0, '09:59:59').isoformat()), ('price', 10.231),
    ('lots', 0), ('rank', 0), ('rank', True), ('price', float('nan')),
    ('strategy', '非授权路'), ('trigger', {}), ('limits', {}),
    ('limits', dict(limits(0), exit_only=True)), ('limits', dict(limits(0), code=B)),
    ('limits', dict(limits(0), observed_at=at(0, '10:01').isoformat()))
])
def test_no_backdated_unverified_or_misidentified_orders(field, value):
    s, d = run(book.initial(), 0, [dict(signal(), **{field: value})])
    assert s['cash'] == 10000 and not d['orders']
    assert d['decisions'][0]['state'] == 'invalid'


def test_holiday_and_out_of_order_and_primary_state_are_rejected():
    s = book.initial()
    assert book.advance(s, at(0), DAYS[1:], [signal()])[0] == s
    started, _ = run(s, 1)
    assert run(started, 0, [signal()])[0] == started
    with pytest.raises(ValueError):
        run(paper_account.initial(at(0)), 0, [signal()])


def test_t_plus_one_split_and_closing_pnl_includes_both_legs_and_costs():
    s, _ = run(book.initial(), 0, [signal()])
    s, d = book.advance(s, at(0, '10:05:05'), DAYS,
                        packets=packet(0, 9.4, hm='10:05:03'))
    assert len(s['orders']) == 1 and not d['strategies'][0]['closed']
    s, d = close(s, 0, 10.2, 10.)
    assert d['settled'] and d['daily_pnl'] == round(s['equity']-10000, 2)
    assert run(s, 0)[0] == s
    day0_cash = s['cash']
    s, d = run(s, 1, packets=packet(1, 11, 10.2))
    assert s['cash'] > day0_cash and d['orders'][0]['shares'] == 400
    assert d['orders'][0]['action'] == 'reduce' and s['positions'][0]['shares'] == 500
    row = d['strategies'][0]
    assert row['realized_pnl'] > 0 and row['closed_pnl'] is None and row['open'] == 1
    again, _ = run(s, 1, packets=packet(1, 11, 10.2))
    assert len(again['orders']) == 2
    s, _ = close(s, 1, 11, 10.2)
    s, d = run(s, 2, packets=packet(2, 10.5, 11))
    assert not book.held_codes(s) and d['orders'][0]['action'] == 'close'
    assert d['strategies'][0]['closed_pnl'] == round(s['cash']-10000, 2)
    assert d['strategies'][0]['wins'] == 1 and d['strategies'][0]['win_rate'] == 100
    cumulative = d['cumulative_strategies'][0]
    assert cumulative['buys'] == cumulative['triggered'] == cumulative['closed'] == 1
    assert cumulative['realized_pnl'] == cumulative['closed_pnl']


def test_no_fabricated_settlement_on_stale_mark_and_next_day_carries_cash():
    s, _ = run(book.initial(), 0, [signal()])
    s, day = book.advance(s, at(0, '15:01'), DAYS, settle=True)
    assert not day['settled'] and day['stale_codes'] == [A] and day['daily_pnl'] is None
    s, day = close(s, 0, 10.2, 10.)
    assert day['settled']
    nxt, d = run(s, 1, packets=packet(1, 10.3, 10.2))
    assert nxt['opening_equity'] == day['equity'] and nxt['cash'] == s['cash']
    assert d['daily_pnl'] == 90 and not d['orders']


@pytest.mark.parametrize('fault', ['stale', 'future', 'wrong_code', 'wrong_day', 'conflict',
                                   'missing_limit', 'limit_down', 'single_price', 'ex_date'])
def test_bad_packet_never_executes(fault):
    s, _ = run(book.initial(), 0, [signal()])
    s, _ = close(s, 0, 10., 10.)
    data = packet(1, 9.4)
    p = data[A]
    if fault == 'stale':
        p['quote']['t'] = at(1, '09:50').isoformat()
    elif fault == 'future':
        p['received_at'] = at(1, '10:01').isoformat()
    elif fault == 'wrong_code':
        p['quote']['code'] = B
    elif fault == 'wrong_day':
        p['limits'] = [limits(0)]
    elif fault == 'conflict':
        p['limits'].append(dict(limits(1), l=8))
    elif fault == 'missing_limit':
        p['limits'] = []
    elif fault == 'limit_down':
        data = packet(1, 9)
    elif fault == 'single_price':
        p['quote'].update(h=9.4, l=9.4)
    else:
        data = packet(1, 9.4, 10.1)
    after, day = run(s, 1, packets=data)
    assert book.held_codes(after) == [A] and not day['orders'] and after['cash'] == s['cash']


def test_day_loss_prevents_reentry_after_stop():
    s, _ = run(book.initial(), 0, [signal()])
    s, _ = run(s, 1, packets=packet(1, 9.5))
    assert not s['pause']['active']
    s, d = book.advance(s, at(1, '10:10:05'), DAYS, [signal(1, B, minute='10:10')])
    assert len(s['orders']) == 2 and d['decisions'][0]['reason'] == '当日亏损暂停'


def breadth(i):
    return dict(day=DAYS[i], t='09:40', up=2501, n=5000, received_at=at(i, '09:40:11').isoformat())


def first_win():
    s, _ = run(book.initial(), 0, [signal()])
    s, _ = book.advance(s, at(0, '10:05:05'), DAYS, packets=packet(0, 11, hm='10:05'))
    s, _ = close(s, 0, 10.2, 10.)
    s, d = run(s, 1, packets=packet(1, 9.5, 10.2))
    assert d['pause']['active'] and not d['pause']['hard'] and not d['observer']['orders']
    frozen = s['cash']
    s, _ = run(s, 2, [signal(2, B)])
    assert book.held_codes(s) == [B] and not s['positions']
    assert len(s['orders']) == 2 and s['cash'] == frozen
    s, _ = close(s, 2, 10.2, 10., code=B)
    s, _ = run(s, 3, packets=packet(3, 11, 10.2, code=B))
    assert not s['pause']['won_day'] and s['observer']['positions']
    s, d = book.advance(s, at(3, '10:20:05'), DAYS, [signal(3, A, minute='10:20')],
                        packet(3, 10.4, 10.2, code=B, hm='10:20'), breadth(2))
    assert s['pause']['won_day'] == DAYS[3] and s['pause']['active']
    assert s['cash'] == frozen and not d['orders'] and s['pause']['won_pnl'] > 0
    return s


def test_resume_only_after_yesterday_profit_and_verified_breadth_then_hard_restop():
    s = first_win()
    for bad in [None, breadth(2), dict(breadth(3), up=2500), dict(breadth(3), up=5001),
                dict(breadth(3), received_at=at(4, '09:41').isoformat())]:
        after, day = run(s, 4, [signal(4)], breadth=bad)
        assert after['pause']['active'] and not day['orders']
    s, d = run(s, 4, [signal(4)], breadth=breadth(3))
    assert not d['pause']['active'] and d['orders'][0]['side'] == 'buy'
    assert s['peak_equity'] > s['risk_peak']
    s, _ = book.advance(s, at(4, '10:05:05'), DAYS, packets=packet(4, 11, hm='10:05'))
    s, _ = close(s, 4, 10.2, 10.)
    s, d = run(s, 5, packets=packet(5, 9.5, 10.2))
    assert s['pause']['hard'] and d['observer'] is None
    s, d = run(s, 6, [signal(6)], breadth=breadth(5))
    assert s['pause']['hard'] and not d['orders']


def test_bare_height_is_not_eligible_for_the_leader_signal():
    x=signal(strategy=LEADER)
    x['trigger']['board']={'pre_streak':4}
    s,day=run(book.initial(),0,[x])
    assert not s['orders'] and '板块领先' in day['decisions'][0]['reason']
