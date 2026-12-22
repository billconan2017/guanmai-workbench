"""Claim guards for the sim2 key reconciliation, on small synthetic samples.

Complements test_real23_ledger.py (private snapshot, skipped when absent):
  * a WRONG claim (same json_index + economics, but the row carries another
    fill's authoritative key) must be refused and the whole transaction
    rolls back: no partial re-key, no DELETE, ids/keys/JSON intact;
  * a missing row is refused the same way;
  * an already-consistent ledger runs a second and third time with ZERO
    changes (ids, keys and xmin identical);
  * a partially re-keyed ledger finishes the remaining claims, no duplicates.
The last three tests preserve a PRE-EXISTING selfcheck defect and are meant
to fail until the cash-chain logic is fixed (business code is out of scope).
Runs only inside the disposable cluster (FUPAN_TEST_DB=1) via
scripts/check_isolated_pipeline.py. Synthetic state only, no real accounts.
"""
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.database import engine
from app.services import order_ledger

pytestmark = pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1',
                                reason='isolated database only')

MIG_PATH = Path(__file__).resolve().parents[1] / 'alembic/versions/20261212_order_key_sim2.py'


def _load_migration():
    spec = importlib.util.spec_from_file_location('sim2_migration_guards', MIG_PATH)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    return mig


class _Op:
    def __init__(self, conn):
        self.conn = conn

    def get_bind(self):
        return self.conn


def _sim1_key(o, i):
    """Pre-sim2 identity key (only used to seed the legacy projection)."""
    raw = f"sim1:{o.get('at') or ''}:{o.get('code')}:{o.get('side')}:{o.get('position_id')}:{i}"
    if len(raw) <= 50:
        return raw
    compact = re.sub(r'[^0-9]', '', o.get('at') or '')[:14]
    prefix = f"sim1:{compact}:{o.get('code')}:{o.get('side')}:{i}:"
    return prefix + hashlib.sha1(raw.encode()).hexdigest()[:50 - len(prefix)]


def fill(at, code, side, price, shares, fees, cash_after, position_id, action,
         pnl=None):
    """One synthetic fill in exactly the JSON state shape (ISO timestamp)."""
    return dict(at=at, code=code, name=code[-1], side=side, action=action,
                price=price, shares=shares, fees=fees, cash_after=cash_after,
                position_id=position_id, pnl=pnl)


def sample_state():
    """A fee-inclusive buy, partial exit and final exit, including every cash mark."""
    orders = [
        fill('2026-12-01T09:36:00+08:00', '600011', 'buy', 10.0, 200, 6.0, 7994.0, 'p1', 'open'),
        fill('2026-12-02T09:36:00+08:00', '600011', 'sell', 11.0, 100, 6.0, 9088.0, 'p1', 'reduce', 91.0),
        fill('2026-12-03T09:36:00+08:00', '600011', 'sell', 9.0, 100, 6.0, 9982.0, 'p1', 'close', -109.0),
    ]
    state = dict(cash=9982.0, rules=dict(initial_cash=10000.0), orders=orders, positions=[])
    assert order_ledger.selfcheck(state)['passed']
    return state


async def _seed(conn, state, *, keys=None):
    await conn.execute(text('DELETE FROM order_record WHERE account_id IN (1,2)'))
    await conn.execute(text('DELETE FROM wb_sim_account'))
    await conn.execute(text('INSERT INTO wb_sim_account(id,state) VALUES(1,CAST(:s AS JSONB))'),
                       {'s': json.dumps(state)})
    for i, o in enumerate(state['orders']):
        row = order_ledger.ledger_row(o, i, legacy=True)
        if keys is not None:
            row['order_id'] = keys[i]
        await conn.execute(order_ledger.INSERT, row)


async def _snapshot(conn):
    rows = (await conn.execute(text(
        'SELECT id, order_id, xmin::text AS xmin, code, direction, filled_amount, remark'
        ' FROM order_record WHERE account_id=1 ORDER BY id'))).mappings().all()
    return [dict(r) for r in rows]


async def _run_upgrade(mig):
    def run(sync_conn):
        mig.op = _Op(sync_conn)
        mig.upgrade()
    async with engine.begin() as c:
        await c.run_sync(run)


async def _cleanup():
    async with engine.begin() as c:
        await c.execute(text('DELETE FROM order_record WHERE account_id IN (1,2)'))
        await c.execute(text('DELETE FROM wb_sim_account'))


async def test_wrong_key_claim_is_refused_and_rolls_back():
    """A row matching json_index+economics but bound to another fill's identity
    (still carrying that other fill's sim2 key) is a WRONG claim: the upgrade
    must fail and roll the whole transaction back."""
    mig = _load_migration()
    state = sample_state()
    fills = state['orders']
    sim1 = [_sim1_key(o, i) for i, o in enumerate(fills)]
    try:
        async with engine.begin() as c:
            await _seed(c, state, keys=sim1)
            # The key needed by the first fill is occupied by a different fill.
            await c.execute(text(
                'UPDATE order_record SET order_id=:k WHERE account_id=1'
                " AND (remark::jsonb->>'json_index')::int = 1"),
                {'k': order_ledger.order_id(fills[0], 0)})
            rows_before = await _snapshot(c)
        # The migration or PostgreSQL uniqueness fence must refuse this collision.
        with pytest.raises((RuntimeError, IntegrityError), match='claimed|reconcil|duplicate key'):
            await _run_upgrade(mig)
        async with engine.connect() as c:
            rows = await _snapshot(c)
            stored = (await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar()
        # Nothing re-keyed, nothing deleted: ids, keys and row versions identical.
        assert rows == rows_before and len(rows) == 3
        expected = list(sim1)
        expected[1] = order_ledger.order_id(fills[0], 0)
        assert [r['order_id'] for r in rows] == expected
        # No genuine fill reached its own authoritative key; JSON untouched.
        auth = [order_ledger.order_id(o, i) for i, o in enumerate(fills)]
        assert [r['order_id'] for r in rows] != auth
        assert stored == state
    finally:
        await _cleanup()
        await engine.dispose()


async def test_missing_row_is_refused_and_rolls_back():
    """Zero matches for a fill is equally fatal and leaves the others as-is."""
    mig = _load_migration()
    state = sample_state()
    sim1 = [_sim1_key(o, i) for i, o in enumerate(state['orders'])]
    try:
        async with engine.begin() as c:
            await _seed(c, state, keys=sim1)
            await c.execute(text(
                "DELETE FROM order_record WHERE account_id=1"
                " AND (remark::jsonb->>'json_index')::int = 2"))
            rows_before = await _snapshot(c)
        with pytest.raises(RuntimeError, match='claimed 0 rows'):
            await _run_upgrade(mig)
        async with engine.connect() as c:
            rows = await _snapshot(c)
        assert rows == rows_before and len(rows) == 2  # fill #0 not partially re-keyed
    finally:
        await _cleanup()
        await engine.dispose()


async def test_consistent_order_second_run_changes_zero_rows():
    """First run converges to the sim2 keys; later runs must write nothing:
    identical ids, keys and row versions (xmin)."""
    mig = _load_migration()
    state = sample_state()
    try:
        async with engine.begin() as c:
            await _seed(c, state, keys=[_sim1_key(o, i) for i, o in enumerate(state['orders'])])
        await _run_upgrade(mig)
        async with engine.connect() as c:
            first = await _snapshot(c)
            consistency = await order_ledger.ledger_consistency(c, state)
        assert consistency['consistent'] and consistency['ledger_rows'] == 3
        assert [r['order_id'] for r in first] == [
            order_ledger.order_id(o, i) for i, o in enumerate(state['orders'])]
        for _ in range(2):
            await _run_upgrade(mig)
            async with engine.connect() as c:
                again = await _snapshot(c)
            assert again == first  # xmin unchanged: no UPDATE was issued
    finally:
        await _cleanup()
        await engine.dispose()


async def test_partially_rekeyed_ledger_converges_without_duplicates():
    """Crash between claims: some rows already sim2, the rest sim1. A rerun
    claims only the remainder; final state equals a clean run, 1 row/fill."""
    mig = _load_migration()
    state = sample_state()
    mixed = [_sim1_key(o, i) for i, o in enumerate(state['orders'])]
    mixed[1] = order_ledger.order_id(state['orders'][1], 1)
    try:
        async with engine.begin() as c:
            await _seed(c, state, keys=mixed)
        await _run_upgrade(mig)
        async with engine.connect() as c:
            rows = await _snapshot(c)
            n = (await c.execute(text(
                'SELECT count(*) FROM order_record WHERE account_id=1'))).scalar()
            consistency = await order_ledger.ledger_consistency(c, state)
        assert n == 3 and consistency['consistent']
        assert [r['order_id'] for r in rows] == [
            order_ledger.order_id(o, i) for i, o in enumerate(state['orders'])]
        # A second run writes nothing at all (same ids, keys and xmin).
        await _run_upgrade(mig)
        async with engine.connect() as c:
            second = await _snapshot(c)
        assert second == rows
    finally:
        await _cleanup()
        await engine.dispose()


def _chain(cash_afters, cash):
    orders = [fill('2026-12-01T09:36:00+08:00' if i == 0 else
                   f'2026-12-0{i + 1}T09:36:00+08:00', '600011', 'buy',
                   10.0, 100, 5.0, ca, 'p1', 'open')
              for i, ca in enumerate(cash_afters)]
    return dict(cash=cash, rules=dict(initial_cash=10000.0), orders=orders,
                positions=[])


def test_selfcheck_cash_chain_uses_running_cash_and_final_balance():
    assert order_ledger.selfcheck(_chain([8995.0, 7990.0], 7990.0))['cash_chain_consistent']
    assert not order_ledger.selfcheck(_chain([8995.0, 7990.0], 9000.0))['cash_chain_consistent']
    assert not order_ledger.selfcheck(_chain([None, 7990.0], 12000.0))['cash_chain_consistent']
    # Even a small drift below the P&L tolerance must fail cash reconciliation.
    state = sample_state()
    state['cash'] += .50
    check = order_ledger.selfcheck(state)
    assert not check['passed'] and not check['cash_chain_consistent'] and check['difference'] == .5
