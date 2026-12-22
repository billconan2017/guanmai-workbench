"""Idempotent fill ledger for the virtual cash account.

order_record is an append-only index of the JSON fills already reconciled in
wb_sim_account.state. History is never rewritten: legacy fills keep their
original JSON and only gain a ledger row keyed by a deterministic order_id.
"""
import hashlib
import json
import logging
import re
from datetime import datetime

from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH, quote_time


def order_id(order, index):
    """Fixed-length namespaced identity key: 'sim2:' + sha1(full identity).
    5 + 40 = 45 chars, ALWAYS <= varchar(50) regardless of timestamp format,
    position_id length or index digits (the sim1 variable-length prefix
    overflowed at index>=10). The digest covers the entire fill identity
    (instant, code, side, position, array index), so it is stable across
    replays/restarts and unique per fill. sim1 rows are reconciled by the
    20261212_order_key_sim2 migration; JSON history is never rewritten."""
    at = order.get('at') or ''
    raw = f"sim1:{at}:{order.get('code')}:{order.get('side')}:{order.get('position_id')}:{index}"
    key = 'sim2:' + hashlib.sha1(raw.encode()).hexdigest()
    assert len(key) == 45 and len(key) <= 50, key
    return key


def ledger_row(order, index, *, legacy=False):
    at = quote_time(order.get('at'))
    gross = round(float(order['price']) * int(order['shares']), 2)
    fees = float(order.get('fees') or 0)
    side = order['side']
    # Buy cash leaves with fees included; sell cash arrives net of fees.
    cash_delta = -(gross + fees) if side == 'buy' else round(gross - fees, 2)
    remark = dict(source='legacy_json_index' if legacy else 'live_fill',
                  json_index=index, action=order.get('action'), fees=fees,
                  cash_delta=cash_delta, cash_after=order.get('cash_after'),
                  gross_yuan=gross,
                  quote_at=order.get('quote_at'), reason=order.get('reason'),
                  signal_id=order.get('signal_id'), position_id=order.get('position_id'))
    if side == 'sell' and order.get('pnl') is not None:
        remark['pnl'] = order['pnl']
    return dict(account_id=1, trade_date=at.date().isoformat() if at else None,
                order_time=at.replace(tzinfo=None) if at else None,
                code=order['code'], name=order.get('name'), direction=side,
                order_type='market', price=float(order['price']),
                quantity=int(order['shares']), filled_qty=int(order['shares']),
                filled_price=float(order['price']),
                # Existing column is BigInteger; the shared readers (old
                # fupan trading_service monthly stats, Portfolio.vue) treat
                # filled_amount as YUAN. Store whole yuan; exact 2-decimal
                # gross stays in remark.gross_yuan, never truncated silently.
                filled_amount=int(round(gross)), status='filled',
                order_id=order_id(order, index), remark=json.dumps(remark, ensure_ascii=False))


INSERT = text("""INSERT INTO order_record
    (account_id,trade_date,order_time,code,name,direction,order_type,price,quantity,
     filled_qty,filled_price,filled_amount,status,order_id,remark)
    VALUES (:account_id,:trade_date,:order_time,:code,:name,:direction,:order_type,:price,:quantity,
     :filled_qty,:filled_price,:filled_amount,:status,:order_id,:remark)
    ON CONFLICT (account_id,order_id) DO NOTHING""")


async def sync_fills(conn, state, *, legacy=False):
    """Write ledger rows for every fill in the JSON state, inside the caller's
    transaction. Idempotent: the unique (account_id,order_id) key makes replays,
    concurrent writers and crash-retries converge to exactly one row per fill.
    Non-fills never enter state['orders'], so nothing else can reach the ledger."""
    rows = [ledger_row(o, i, legacy=legacy) for i, o in enumerate(state.get('orders', []))]
    for row in rows:
        await conn.execute(INSERT, row)
    return len(rows)


async def index_legacy(conn, state):
    """One-time index of reconciled historical fills. Requires the caller to
    have verified cash_after chain and cost bases first; never mutates JSON."""
    return await sync_fills(conn, state, legacy=True)


async def backfill_verified_history():
    """Startup reconciliation: the existing JSON fills are the source of truth.
    Only when the cash chain and the equity-vs-realized self-check both pass do
    we index them into the (possibly empty) ledger. Never rewrites history and
    never touches cash. An empty ledger with no JSON fills stays empty."""
    async with engine.begin() as c:
        state = (await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1 FOR UPDATE'))).scalar()
        if not state or not (state.get('orders') or state.get('prior_account')):
            return dict(indexed=0, reason='no_json_fills')
        from app.services.paper_periods import all_periods
        periods = list(all_periods(state))
        check = selfcheck(state)
        if not all(selfcheck(period)['passed'] for period in periods):
            logging.getLogger(__name__).error('Legacy fill index skipped: self-check failed %s', check)
            return dict(indexed=0, reason='selfcheck_failed', selfcheck=check)
        n = 0
        for period in periods:
            n += await index_legacy(c, period)
        consistency = await ledger_consistency(c, state)
        return dict(indexed=n, selfcheck=check, consistency=consistency)


def selfcheck(state):
    """cash + open-position market value - same-basis initial vs independent
    cumulative P&L (realized fills + open-position unrealized at cost basis).
    Tolerance 1 yuan. Returns a report, never writes."""
    initial = float(state['rules']['initial_cash'])
    open_positions = [p for p in state['positions'] if not p.get('closed_at')]
    open_mv = sum(float(p['shares']) * float(p['mark']) for p in open_positions)
    equity_delta = round(float(state['cash']) + open_mv - initial, 2)
    # Independent basis: per-fill sell pnl recorded at settlement time, plus
    # open positions marked against their fee-inclusive cost basis.
    realized = round(sum(float(o['pnl']) for o in state['orders']
                       if o['side'] == 'sell' and o.get('pnl') is not None), 2)
    unrealized = round(sum(float(p['shares']) * float(p['mark']) - float(p['cost'])
                         for p in open_positions), 2)
    independent = round(realized + unrealized, 2)
    # Cross-check the cash chain from the same initial with fees included.
    cash = initial
    chain_ok = True
    for o in state['orders']:
        gross = round(float(o['price']) * int(o['shares']), 2)
        fees = float(o.get('fees') or 0)
        cash = round(cash - gross - fees, 2) if o['side'] == 'buy' else round(cash + gross - fees, 2)
        if o.get('cash_after') is not None and abs(cash - float(o['cash_after'])) > 0.005:
            chain_ok = False
    # Validate the terminal balance independently of P&L and optional legacy
    # per-fill marks. A matching realized P&L cannot excuse missing cash.
    chain_ok = chain_ok and abs(cash - float(state['cash'])) <= 0.005
    diff = round(abs(equity_delta - independent), 2)
    return dict(initial_cash=initial, cash=float(state['cash']), open_market_value=round(open_mv, 2),
                equity_delta=equity_delta, independent_realized_pnl=realized,
                open_unrealized_pnl=unrealized, independent_total_pnl=independent,
                difference=diff, passed=diff <= 1.0 and chain_ok,
                cash_chain_consistent=chain_ok, fills=len(state['orders']),
                open_positions=len(open_positions))


async def ledger_consistency(conn, state):
    """Every JSON fill has exactly one ledger row with identical economics."""
    rows = (await conn.execute(text(
        "SELECT order_id,direction,code,price,quantity,filled_qty,filled_price,filled_amount,status,remark "
        "FROM order_record WHERE account_id=1"))).mappings().all()
    by_id = {r['order_id']: r for r in rows}
    problems = []
    from app.services.paper_periods import all_periods
    fills = [(i, o) for period in all_periods(state)
             for i, o in enumerate(period.get('orders', []))]
    for i, o in fills:
        oid = order_id(o, i)
        r = by_id.get(oid)
        if r is None:
            problems.append(dict(order_id=oid, issue='missing_ledger_row'))
            continue
        gross = round(float(o['price']) * int(o['shares']), 2)
        if (r['direction'] != o['side'] or r['code'] != o['code']
                or abs(float(r['filled_price']) - float(o['price'])) > 1e-9
                or int(r['filled_qty']) != int(o['shares'])
                or int(r['filled_amount']) != int(round(gross))
                or r['status'] != 'filled'):
            problems.append(dict(order_id=oid, issue='economics_mismatch'))
    expected = {order_id(o, i) for i, o in fills}
    if len(expected) != len(fills):
        problems.append(dict(issue='duplicate_fill_identity'))
    extra = [oid for oid in by_id if oid not in expected]
    for oid in extra:
        problems.append(dict(order_id=oid, issue='ledger_row_without_json_fill'))
    return dict(ledger_rows=len(rows), json_fills=len(fills),
                consistent=not problems, problems=problems)
