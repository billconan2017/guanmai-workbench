"""Reconcile sim-account ledger keys to the fixed-length sim2 namespace.

order_record.order_id is varchar(50). The sim1 compact prefix varied with
index digits and overflowed at index>=10; order_ledger.order_id now emits a
fixed 45-char 'sim2:'+sha1(full identity) key.

Contract (owner, 2026-12-12 20:24): existing projection rows are CLAIMED
one-by-one inside the SAME transaction as the key UPDATE, matched by the
JSON array index (remark.json_index) plus every economic field. No DELETE,
no reliance on a later startup backfill: a failure between steps must never
leave a correct ledger empty. Cash and the JSON fills are never touched, and
rows that do not belong to this projection (other accounts, unmatched rows)
are preserved untouched. The upgrade refuses (rolls back) unless every JSON
fill has exactly one matching row and the counts reconcile N-to-N.

Idempotent: rows already carrying the correct sim2 key are verified and left
alone; a second run re-keyes nothing.
"""
import hashlib
import json

from alembic import op
from sqlalchemy import text

revision = '20261212_order_key_sim2'
down_revision = '20261212_fill_amount_yuan'
branch_labels = None
depends_on = None


def _identity(order, index):
    # Mirror order_ledger.order_id's raw identity string exactly.
    at = order.get('at') or ''
    raw = f"sim1:{at}:{order.get('code')}:{order.get('side')}:{order.get('position_id')}:{index}"
    return 'sim2:' + hashlib.sha1(raw.encode()).hexdigest()


def upgrade():
    conn = op.get_bind()
    state = conn.execute(text(
        'SELECT state FROM wb_sim_account WHERE id=1 FOR UPDATE')).scalar()
    orders = (state or {}).get('orders') or []
    if not orders:
        return  # nothing to claim; any existing rows are left untouched
    rows = conn.execute(text(
        "SELECT id, order_id, trade_date, code, name, direction, price, quantity,"
        " filled_qty, filled_price, filled_amount, status, remark"
        " FROM order_record WHERE account_id=1 ORDER BY id")).mappings().all()

    def claim(o, i):
        """Unique row for JSON fill i: remark.json_index plus full economics."""
        gross = round(float(o['price']) * int(o['shares']), 2)
        fees = float(o.get('fees') or 0)
        out = []
        for r in rows:
            try:
                meta = json.loads(r['remark']) if r['remark'] else {}
            except (TypeError, ValueError):
                continue
            if meta.get('json_index') != i:
                continue
            if meta.get('source') not in ('legacy_json_index', 'live_fill'):
                continue
            if (r['code'] != o['code'] or r['direction'] != o['side']
                    or r['status'] != 'filled'
                    or int(r['filled_qty']) != int(o['shares'])
                    or int(r['quantity']) != int(o['shares'])
                    or abs(float(r['filled_price']) - float(o['price'])) > 1e-9
                    or abs(float(r['price']) - float(o['price'])) > 1e-9
                    or int(r['filled_amount']) != int(round(gross))
                    or abs(float(meta.get('gross_yuan', gross)) - gross) > 0.005
                    or abs(float(meta.get('fees', -1)) - fees) > 0.005):
                continue
            ca = o.get('cash_after')
            if ca is not None and abs(float(meta.get('cash_after', ca)) - float(ca)) > 0.005:
                continue
            out.append(r)
        return out

    updates = []
    claimed_ids = set()
    for i, o in enumerate(orders):
        matches = claim(o, i)
        if len(matches) != 1:
            raise RuntimeError(
                f'20261212_order_key_sim2: JSON fill #{i} ({o["code"]} {o["side"]}) '
                f'claimed {len(matches)} rows, expected exactly 1; refusing to '
                f're-key a ledger that does not reconcile 1:1')
        r = matches[0]
        if r['id'] in claimed_ids:
            raise RuntimeError(f'20261212_order_key_sim2: row {r["id"]} claimed twice')
        claimed_ids.add(r['id'])
        key = _identity(o, i)
        if r['order_id'] != key:
            updates.append((key, r['id']))
    n = len(orders)
    if len(claimed_ids) != n or len(rows) < n:
        raise RuntimeError(
            f'20261212_order_key_sim2: reconciliation failed '
            f'({len(claimed_ids)} claimed vs {n} JSON fills, {len(rows)} rows)')
    # Same transaction: every UPDATE lands or none does (alembic wraps the
    # migration in one transaction). Rows outside the projection are untouched.
    for key, rid in updates:
        conn.execute(text('UPDATE order_record SET order_id=:k WHERE id=:i AND account_id=1'),
                     {'k': key, 'i': rid})
    # Post-check inside the same transaction: exactly one row per JSON fill,
    # all under its authoritative sim2 key, count N-to-N.
    after = conn.execute(text(
        "SELECT order_id, count(*) AS n FROM order_record WHERE account_id=1"
        " GROUP BY order_id")).mappings().all()
    by_key = {r['order_id']: r['n'] for r in after}
    matched = sum(1 for i, o in enumerate(orders) if by_key.get(_identity(o, i)) == 1)
    if matched != n:
        raise RuntimeError(
            f'20261212_order_key_sim2: post-check {matched}/{n} fills under '
            f'authoritative sim2 keys; refusing to commit')


def downgrade():
    # One-way namespace reconciliation: the variable-length sim1 keys are not
    # reconstructible from the digest, and re-keying back would re-introduce
    # the varchar(50) overflow. No-op keeps every row valid.
    pass
