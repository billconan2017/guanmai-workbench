"""Passive quote fallback for open positions. No DB, transport or ledger."""
from datetime import datetime, timedelta
from copy import deepcopy

import pytest

from app.services.data_evidence import SH
from app.services.paper_account import fill_held_quotes, fresh, exit_blocker


NOW = datetime(2026, 12, 21, 13, 40, 12, tzinfo=SH)
CODE = '600658'
HELD = {CODE: {'mark_at': (NOW - timedelta(minutes=4)).isoformat()}}
LM, YZ = 'market_snapshot_all', 'market_snapshot_youzi'


def quote(seconds=55, **extra):
    return {**dict(dm=CODE, t=(NOW - timedelta(seconds=seconds)).isoformat(), yc=10,
                   o=9.9, h=10.3, l=9.8, p=10, pc=0, v=120000, cje=120000000), **extra}


def item(*rows, received=NOW, status='ready'):
    return dict(status=status, fetched_at=received, payload=list(rows))


def youzi(seconds=50):
    row = quote(seconds, src='youzi')
    row['amt'] = row.pop('cje')
    return row


def test_fresh_direct_quote_and_nonheld_candidates_untouched():
    direct = quote(90)
    packet = {CODE: dict(quote=direct), '600519': {}}
    fill_held_quotes(packet, HELD, {LM: item(quote(), quote(dm='600519'))}, NOW)
    assert packet[CODE]['quote'] is direct and not packet['600519']


def test_select_freshest_available_snapshot_without_mutating_input():
    ev = {LM: item(quote(80)), YZ: item(youzi(), received=NOW-timedelta(seconds=10))}
    original = deepcopy(ev)
    packet = {CODE: dict(quote=quote(121))}
    fill_held_quotes(packet, HELD, ev, NOW)
    q = packet[CODE]['quote']
    assert fresh(q, NOW) and q['quote_source'] == YZ and q['v'] == 120000
    assert q['t'] == youzi()['t'] and q['observed_at'] == ev[YZ]['fetched_at'].isoformat()
    assert q['cje'] == youzi()['amt'] and ev == original
    assert exit_blocker(q, {}, q['p'], NOW)[0] == 'limits_unavailable'


def test_same_second_prefer_liangmai_and_normalize_wan_lots():
    packet = {CODE: {}}
    fill_held_quotes(packet, HELD, {LM:item(quote(50, v=12), status='local'), YZ:item(youzi())}, NOW)
    q = packet[CODE]['quote']
    assert q['quote_source'] == LM and q['raw_volume'] == 12 and q['v'] == 120000


@pytest.mark.parametrize('ev', [
    {LM:item(quote(121))}, {YZ:item(youzi(121))}, {LM:item(quote(86400))}, {LM:item(quote(-1))},
    {LM:item(quote(), received=NOW + timedelta(seconds=1))},
    {LM:item(quote(), received=NOW - timedelta(seconds=60))},
    {LM:item(quote(), received=None)}, {LM:item(quote(), status='error')},
    {LM:item(quote(), quote())}, {LM:item(quote(dm=CODE+'.SZ'))},
    {LM:item(quote(sf=1))}, {LM:item(quote(pc=9))}, {LM:item(quote(l=10.1))},
    {LM:item(quote(v=0))}, {LM:item(quote(v=300))}, {LM:item(quote(cje=None))},
    {YZ:item(quote())},
])
def test_no_lookahead_stale_duplicate_suspended_or_unverified_quote(ev):
    packets = {CODE: {}}
    fill_held_quotes(packets, HELD, ev, NOW)
    assert 'quote' not in packets[CODE]


def test_no_price_regression_rebinding_or_bypassing_duplicate_check():
    ev = {LM:item(quote())}
    packets = {CODE: {}}
    fill_held_quotes(packets, HELD, ev, NOW, ambiguous={CODE})
    fill_held_quotes(packets, {CODE: {'mark_at':quote(25)['t']}}, ev, NOW)
    assert not packets[CODE]
    packets[CODE]['limits'] = [dict(h=11, l=9)]
    fill_held_quotes(packets, HELD, ev, NOW)
    assert 'quote' not in packets[CODE]


def test_block_preopen_quote_and_keep_original_120s_guard():
    packets = {CODE: {}}
    fill_held_quotes(packets, HELD, {YZ:item(youzi(120))}, NOW)
    assert fresh(packets[CODE]['quote'], NOW)
    opening = NOW.replace(minute=0)
    row = quote(t=(opening-timedelta(seconds=30)).isoformat())
    empty = {CODE:{}}
    fill_held_quotes(empty, {CODE:{}}, {LM:item(row, received=opening)}, opening)
    assert not empty[CODE]


def test_t_plus_one_mark_recovers_without_sale_or_cash_change():
    from app.services.paper_account import advance, initial
    day = NOW.date().isoformat()
    position = dict(code=CODE, buy_day=day, shares=100, price=10.5, mark=10.5,
                    mark_at=quote(300)['t'], high_water=10.5)
    original = initial(NOW)
    original['positions'].append(position)
    packets = {CODE: {'quote':quote(300)}}
    _, before = advance(original, NOW, [day], [], packets, {})
    assert before['stale_codes'] == [CODE]
    fill_held_quotes(packets, {CODE:position}, {YZ:item(youzi())}, NOW)
    updated, after = advance(original, NOW, [day], [], packets, {})
    assert not after['stale_codes'] and after['hold_notes'][0]['reason'] == 'T+1 锁定'
    assert updated['positions'][0]['mark_at'] == youzi()['t']
    assert updated['positions'][0]['mark'] == 10 and original['positions'][0]['mark'] == 10.5
    assert updated['orders'] == [] and updated['cash'] == original['cash']
