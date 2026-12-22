"""Fill-ledger idempotency, concurrency, crash-atomicity and history indexing.

DB tests run only inside the disposable cluster (FUPAN_TEST_DB=1).
"""
import asyncio
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from app.database import engine
from app.services import order_ledger
from app.services.paper_account import initial, advance, costs

SH = ZoneInfo('Asia/Shanghai')


def at(s):
    return datetime.fromisoformat(s).replace(tzinfo=SH)


CAL = ['2026-11-16', '2026-11-17', '2026-11-18']
MKT = dict(allowed=True, reason='通过')


def setup():
    now = at('2026-11-16T09:00:00')
    state = initial(now)
    s = dict(id=100, trade_date='2026-11-16', created_at=at('2026-11-16T09:26:00'),
             code='000530', name='测试')
    bar = dict(t='2026-11-16 09:35:00', o=10, c=10.1, h=10.2, l=9.9, v=100, sf=0)
    q = dict(t='2026-11-16 09:36:00', p=10.12, yc=10, v=100, h=10.2, l=9.9, pc=1.2)
    packet = {'000530': dict(quote=q, minutes=[bar], limits=[dict(t='2026-11-16', h=11, l=9)])}
    return state, s, packet


def bought_state():
    state, s, p = setup()
    state, _ = advance(state, at('2026-11-16T09:36:00'), CAL, [s], p, MKT)
    p['000530']['quote']['t'] = '2026-11-16 09:40:00'
    state, _ = advance(state, at('2026-11-16T09:40:00'), CAL, [s], p, MKT)
    assert len(state['orders']) == 1 and state['orders'][0]['side'] == 'buy'
    return state, s, p


def test_buy_deducts_cost_with_fees_and_sell_adds_net_proceeds():
    state, s, p = bought_state()
    o = state['orders'][0]
    gross = round(o['price'] * o['shares'], 2)
    fee = costs(gross, 'buy', state['rules'])
    assert o['fees'] == fee
    assert state['cash'] == round(100000 - gross - fee, 2)
    # T+1 stop-loss sale next day at a verified quote (mirrors the existing
    # virtual-account stop scenario: mark below the -4% stop line).
    p['000530']['quote'].update(t='2026-11-17 09:31:00', p=9.4, l=9.4, h=10.2, pc=-7.1)
    p['000530']['limits'] = [dict(t='2026-11-17', h=11.13, l=9.11)]
    state, _ = advance(state, at('2026-11-17T09:31:00'), CAL, [], p, MKT)
    sells = [o for o in state['orders'] if o['side'] == 'sell']
    assert len(sells) == 1
    sell = sells[0]
    sgross = round(sell['price'] * sell['shares'], 2)
    sfee = costs(sgross, 'sell', state['rules'])
    assert sell['fees'] == sfee
    assert state['cash'] == round(100000 - gross - fee + sgross - sfee, 2)
    check = order_ledger.selfcheck(state)
    assert check['passed'] and check['difference'] <= 1.0


def test_selfcheck_flags_broken_chain_and_non_fills_never_enter_orders():
    state, s, p = bought_state()
    assert order_ledger.selfcheck(state)['passed']
    broken = json.loads(json.dumps(state))
    broken['cash'] = round(broken['cash'] - 50, 2)
    check = order_ledger.selfcheck(broken)
    assert not check['passed'] and check['difference'] > 1.0
    # Rejected candidates produce decisions, never orders.
    state2, s2, p2 = setup()
    p2['000530']['quote']['p'] = 10.9  # chase beyond 1%
    state2, d = advance(state2, at('2026-11-16T09:36:00'), CAL, [s2], p2, MKT)
    assert not state2['orders'] and d['decisions']


def test_order_id_is_deterministic_and_unique_per_fill():
    state, _, _ = bought_state()
    o = state['orders'][0]
    assert order_ledger.order_id(o, 0) == order_ledger.order_id(dict(o), 0)
    assert order_ledger.order_id(o, 0) != order_ledger.order_id(o, 1)
    # order_record.order_id is varchar(50): real ISO-timestamp fills must fit.
    real = dict(o, at='2026-11-27T10:11:45.236167+08:00', position_id='23022')
    key = order_ledger.order_id(real, 3)
    assert len(key) <= 50
    assert key == order_ledger.order_id(dict(real), 3)          # stable replay
    assert key != order_ledger.order_id(dict(real, code='000531'), 3)
    assert key != order_ledger.order_id(real, 4)
    two_digit = order_ledger.order_id(real, 22)   # two-digit index must still fit
    assert len(two_digit) <= 50 and two_digit != key
    # sim2 is FIXED length: index digits / position_id length / timestamp
    # format can never overflow varchar(50) (the sim1 prefix did at index>=10).
    for idx in (0, 9, 10, 99, 12345):
        for pid in ('0', '9862', 'x' * 60):
            for at in ('2026-11-27T10:11:45.236167+08:00', '20261127101145', ''):
                k = order_ledger.order_id(dict(real, position_id=pid, at=at), idx)
                assert k.startswith('sim2:') and len(k) == 45
    assert order_ledger.order_id(real, 10) != order_ledger.order_id(real, 1)
    long_a = order_ledger.order_id(dict(real, position_id='23022'), 0)
    long_b = order_ledger.order_id(dict(real, position_id='99999'), 0)
    assert long_a != long_b                                     # identity hashed, not dropped
    row = order_ledger.ledger_row(o, 0)
    assert row['direction'] == 'buy' and row['status'] == 'filled'
    assert row['filled_qty'] == o['shares'] and row['filled_price'] == o['price']
    gross = round(o['price'] * o['shares'], 2)
    assert row['filled_amount'] == int(round(gross))
    remark = json.loads(row['remark'])
    assert remark['gross_yuan'] == gross
    assert remark['cash_delta'] == -(gross + o['fees'])
    assert remark['cash_after'] == o['cash_after']


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_retry_concurrency_and_crash_atomicity(tmp_path):
    state, _, _ = bought_state()
    try:
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM order_record WHERE account_id=1'))
            await c.execute(text('DELETE FROM wb_sim_account'))
            await c.execute(text('INSERT INTO wb_sim_account(id,state) VALUES(1,CAST(:s AS JSONB))'),
                            {'s': json.dumps(state)})
        # 1) retry: same fills synced twice -> exactly one row per fill.
        async with engine.begin() as c:
            await order_ledger.sync_fills(c, state)
        async with engine.begin() as c:
            await order_ledger.sync_fills(c, state)
        async with engine.connect() as c:
            n = (await c.execute(text('SELECT count(*) FROM order_record WHERE account_id=1'))).scalar()
        assert n == len(state['orders']) == 1
        # 2) concurrency: two writers race on the same state; unique key converges.
        async def writer():
            async with engine.begin() as c:
                locked = (await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1 FOR UPDATE'))).scalar()
                await order_ledger.sync_fills(c, locked)
        await asyncio.gather(writer(), writer(), writer())
        async with engine.connect() as c:
            n = (await c.execute(text('SELECT count(*) FROM order_record WHERE account_id=1'))).scalar()
        assert n == 1
        # 3) crash between state update and commit: both roll back together.
        before_cash = state['cash']
        with pytest.raises(RuntimeError):
            async with engine.begin() as c:
                changed = json.loads(json.dumps(state))
                changed['cash'] = round(changed['cash'] - 123.45, 2)
                await c.execute(text('UPDATE wb_sim_account SET state=CAST(:s AS JSONB) WHERE id=1'),
                                {'s': json.dumps(changed)})
                await order_ledger.sync_fills(c, changed)
                raise RuntimeError('simulated crash before commit')
        async with engine.connect() as c:
            after = (await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar()
            n = (await c.execute(text('SELECT count(*) FROM order_record WHERE account_id=1'))).scalar()
        assert after['cash'] == before_cash and n == 1
        # 4) a new real fill after the crash lands exactly once on retry.
        state2, s, p = bought_state()
        p['000530']['quote'].update(t='2026-11-17 09:31:00', p=9.4, l=9.4, h=10.2, pc=-7.1)
        p['000530']['limits'] = [dict(t='2026-11-17', h=11.13, l=9.11)]
        state2, _ = advance(state2, at('2026-11-17T09:31:00'), CAL, [], p, MKT)
        async with engine.begin() as c:
            await c.execute(text('UPDATE wb_sim_account SET state=CAST(:s AS JSONB) WHERE id=1'),
                            {'s': json.dumps(state2)})
            await order_ledger.sync_fills(c, state2)
        async with engine.begin() as c:
            await order_ledger.sync_fills(c, state2)  # retry
        async with engine.connect() as c:
            rows = (await c.execute(text('SELECT direction,filled_qty FROM order_record WHERE account_id=1 ORDER BY id'))).all()
            consistency = await order_ledger.ledger_consistency(c, state2)
        assert [r[0] for r in rows] == ['buy', 'sell']
        assert consistency['consistent'] and consistency['ledger_rows'] == 2
        check = order_ledger.selfcheck(state2)
        assert check['passed'] and check['open_positions'] == 0
    finally:
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM order_record WHERE account_id=1'))
            await c.execute(text('DELETE FROM wb_sim_account'))
        await engine.dispose()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_legacy_json_index_requires_selfcheck_and_never_rewrites_history():
    state, _, _ = bought_state()
    original = json.dumps(state, sort_keys=True)
    try:
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM order_record WHERE account_id=1'))
            await c.execute(text('DELETE FROM wb_sim_account'))
            await c.execute(text('INSERT INTO wb_sim_account(id,state) VALUES(1,CAST(:s AS JSONB))'),
                            {'s': json.dumps(state)})
        result = await order_ledger.backfill_verified_history()
        assert result['indexed'] == 1 and result['consistency']['consistent']
        # Idempotent restart.
        again = await order_ledger.backfill_verified_history()
        assert again['indexed'] == 1
        async with engine.connect() as c:
            stored = (await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar()
            n = (await c.execute(text('SELECT count(*) FROM order_record WHERE account_id=1'))).scalar()
            remark = (await c.execute(text("SELECT remark FROM order_record WHERE account_id=1"))).scalar()
        assert json.dumps(stored, sort_keys=True) == original  # history untouched
        assert n == 1 and json.loads(remark)['source'] == 'legacy_json_index'
        # Broken history is refused, not indexed.
        async with engine.begin() as c:
            await c.execute(text("UPDATE wb_sim_account SET state=jsonb_set(state,'{cash}','1') WHERE id=1"))
            await c.execute(text('DELETE FROM order_record WHERE account_id=1'))
        refused = await order_ledger.backfill_verified_history()
        assert refused['indexed'] == 0 and refused['reason'] == 'selfcheck_failed'
        # Empty ledger + empty JSON stays empty (distinct from legacy JSON case).
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM wb_sim_account'))
        empty = await order_ledger.backfill_verified_history()
        assert empty == dict(indexed=0, reason='no_json_fills')
    finally:
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM order_record WHERE account_id=1'))
            await c.execute(text('DELETE FROM wb_sim_account'))
        await engine.dispose()


def staged_partial_state():
    """Real buy, then a staged 8% take-profit TRIM (partial sale) next day:
    an open position with unrealized P&L, realized_partial and both fee legs."""
    state, s, p = bought_state()
    from app.services import dynamic_entry
    state['rules']['version'] = dynamic_entry.VERSION
    state['rules']['management'] = dict(version='staged-paper-v1',
                                        effective_at=at('2026-11-16T09:00:00').isoformat(),
                                        tranche_weight=.10)
    p['000530']['quote'].update(t='2026-11-17 09:31:00', p=11.0, yc=10, v=100,
                                h=11.05, l=9.9, pc=10.0)
    p['000530']['limits'] = [dict(t='2026-11-17', h=11.13, l=9.11)]
    state, _ = advance(state, at('2026-11-17T09:31:00'), CAL, [], p, MKT)
    sells = [o for o in state['orders'] if o['side'] == 'sell']
    assert len(sells) == 1 and sells[0]['action'] == 'reduce'
    pos = state['positions'][0]
    assert not pos.get('closed_at') and pos.get('trimmed_at')
    return state, s, p


def test_selfcheck_covers_open_unrealized_partial_sale_and_fees():
    state, s, p = staged_partial_state()
    buy = state['orders'][0]
    sell = next(o for o in state['orders'] if o['side'] == 'sell')
    pos = state['positions'][0]
    # Fees on BOTH legs, sell leg includes stamp duty.
    assert buy['fees'] == costs(round(buy['price'] * buy['shares'], 2), 'buy', state['rules'])
    sgross = round(sell['price'] * sell['shares'], 2)
    assert sell['fees'] == costs(sgross, 'sell', state['rules'])
    assert sell['fees'] > costs(sgross, 'buy', state['rules'])  # stamp duty present
    # Partial economics: proportional cost basis, remainder stays open.
    assert sell['shares'] < buy['shares'] and pos['shares'] == buy['shares'] - sell['shares']
    assert sell['pnl'] == round(sgross - sell['fees'] - sell['evidence']['cost_basis'], 2)
    assert pos['realized_partial'] == sell['pnl']
    check = order_ledger.selfcheck(state)
    assert check['open_positions'] == 1
    expected_unrealized = round(pos['shares'] * pos['mark'] - pos['cost'], 2)
    assert check['open_unrealized_pnl'] == expected_unrealized != 0
    assert check['independent_realized_pnl'] == sell['pnl']
    assert check['cash_chain_consistent'] and check['passed'] and check['difference'] <= 1.0
    # The open-position basis is really checked: corrupting it must fail,
    # even though every realised fill still reconciles perfectly.
    broken = json.loads(json.dumps(state))
    broken['positions'][0]['cost'] = round(broken['positions'][0]['cost'] + 50, 2)
    bad = order_ledger.selfcheck(broken)
    assert not bad['passed'] and bad['difference'] > 1.0
    # Corrupting only the mark moves BOTH equity and the independent basis
    # (tautological by design), but the cash chain stays intact — the check
    # that catches a mark/cash inconsistency is the chain, verified above.
    # A mark-only edit therefore still reconciles; assert that explicitly so
    # the coverage boundary is documented, not silently assumed.
    broken2 = json.loads(json.dumps(state))
    broken2['positions'][0]['mark'] = round(broken2['positions'][0]['mark'] + 1.0, 2)
    moved = order_ledger.selfcheck(broken2)
    assert moved['cash_chain_consistent'] and moved['passed']
    assert moved['open_unrealized_pnl'] == round(check['open_unrealized_pnl'] + pos['shares'], 2)
    # But a mark that disagrees with the recorded cash chain fails.
    broken3 = json.loads(json.dumps(state))
    broken3['cash'] = round(broken3['cash'] + 25, 2)
    assert not order_ledger.selfcheck(broken3)['passed']


def test_selfcheck_partial_then_full_close_sums_realized_legs():
    state, s, p = staged_partial_state()
    trim = next(o for o in state['orders'] if o['side'] == 'sell')
    # Next day the trailing drawdown exits the remainder in full.
    p['000530']['quote'].update(t='2026-11-18 09:31:00', p=10.5, yc=11.0, v=100,
                                h=11.05, l=10.4, pc=-4.5)
    p['000530']['limits'] = [dict(t='2026-11-18', h=12.1, l=9.9)]
    state, _ = advance(state, at('2026-11-18T09:31:00'), CAL, [], p, MKT)
    sells = [o for o in state['orders'] if o['side'] == 'sell']
    assert len(sells) == 2 and sells[-1]['action'] == 'close'
    pos = state['positions'][0]
    assert pos.get('closed_at')
    assert pos['pnl'] == round(trim['pnl'] + sells[-1]['pnl'], 2)
    check = order_ledger.selfcheck(state)
    assert check['open_positions'] == 0 and check['open_unrealized_pnl'] == 0
    assert check['independent_realized_pnl'] == pos['pnl']
    assert check['passed'] and check['cash_chain_consistent'] and check['difference'] <= 1.0
