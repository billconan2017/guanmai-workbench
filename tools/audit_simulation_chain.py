"""Read-only reconciliation of the local virtual account, its fills and daily marks."""
import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import date
import json
import os
from pathlib import Path
import sys

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
if __name__ == "__main__":
    # Same local socket as daily_feed_acceptance.py. No gateway or startup hooks.
    os.environ.setdefault("PG_HOST", str(Path.home() / ".local/share/guanmai/postgres/socket"))
    os.environ.setdefault("PG_PORT", "55440")
    os.environ.setdefault("PG_DATABASE", "postgres")

from app.database import engine
from app.services import order_ledger
from app.services.data_evidence import quote_time
from app.services.paper_account import costs


def fill_rules(state, at):
    for period in state.get("rule_history", []):
        if at < quote_time(period["ended_at"]):
            return period["rules"]
    return state["rules"]


def reconcile(state, ledger, daily, day):
    """Replay by position, carrying average cost through partial exits."""
    issues = []
    unavailable = []

    def check(condition, item, reason):
        if not condition:
            issues.append({"item": item, "reason": reason})

    orders = state["orders"]
    by_id = {row["order_id"]: row for row in ledger}
    check(len(by_id) == len(ledger), "order_record", "duplicate_order_id")
    check(len(ledger) == len(orders), "order_record", "row_count")
    check(day in daily, day, "missing_daily_statement")
    seen_fills, buy_signals = set(), set()
    grouped = defaultdict(list)
    previous_at = None
    for index, order in enumerate(orders):
        at = quote_time(order["at"])
        check(previous_at is None or previous_at <= at, index, "fill_order")
        previous_at = at
        grouped[at.date().isoformat()].append((index, order))
        expected = order_ledger.ledger_row(order, index)
        actual = by_id.get(expected["order_id"])
        if actual is None:
            check(False, index, "missing_ledger_row")
        else:
            fields = ("trade_date", "order_time", "direction", "code", "price", "quantity",
                      "filled_qty", "filled_price", "filled_amount", "status")
            for field in fields:
                check(actual[field] == expected[field], index, "ledger_" + field)
            remark = json.loads(actual["remark"])
            for field, value in json.loads(expected["remark"]).items():
                if field not in ("reason", "source"):
                    check(remark.get(field) == value, index, "ledger_" + field)
        identity = (at, order["position_id"], order["side"], order["code"], order["shares"], order["price"])
        check(identity not in seen_fills, index, "duplicate_fill")
        seen_fills.add(identity)
        if order["side"] == "buy":
            signal = order.get("signal_id")
            check(signal is not None and signal not in buy_signals, index, "duplicate_or_missing_buy_signal")
            buy_signals.add(signal)

    cash = previous_equity = state["rules"]["initial_cash"]
    holdings = {}
    realized = Counter()
    marks_checked = 0
    days_checked = 0
    for session in sorted(set(daily) | set(grouped)):
        sides = Counter()
        for index, order in grouped[session]:
            side, qty, key = order["side"], order["shares"], order["position_id"]
            check(qty > 0 and qty % 100 == 0, index, "lot_size")
            gross = round(qty * order["price"], 2)
            fee = costs(gross, side, fill_rules(state, quote_time(order["at"])))
            check(fee == order["fees"], index, "fee")
            sides[side] += 1
            if side == "buy":
                pos = holdings.setdefault(key, dict(code=order["code"], qty=0, cost=0, locked=0))
                pos["locked"] += qty
                pos["qty"] += qty
                pos["cost"] = round(pos["cost"] + round(gross + fee, 2), 2)
                cash = round(cash - round(gross + fee, 2), 2)
            else:
                pos = holdings.get(key)
                if side != "sell" or not pos or qty > pos["qty"]:
                    check(False, index, "invalid_sale")
                    continue
                check(qty <= pos["qty"] - pos["locked"], index, "t_plus_one")
                basis = pos["cost"] if qty == pos["qty"] else round(pos["cost"] * qty / pos["qty"], 2)
                pnl = round(gross - fee - basis, 2)
                check(order.get("pnl") == pnl, index, "sale_pnl")
                realized[key] = round(realized[key] + pnl, 2)
                cash = round(cash + gross - fee, 2)
                pos["qty"] -= qty
                pos["cost"] = round(pos["cost"] - basis, 2)
                if not pos["qty"]:
                    del holdings[key]
            check(pos["code"] == order["code"], index, "position_code")
            check(cash == order.get("cash_after"), index, "cash_after")

        for pos in holdings.values():
            pos["locked"] = 0
        if session > day:
            continue
        row = daily.get(session)
        if not row:
            check(False, session, "missing_daily_statement")
            continue
        days_checked += 1
        for field, value in (("cash", cash), ("buys", sides["buy"]), ("sells", sides["sell"]),
                             ("positions", len(holdings))):
            check(row.get(field) == value, session, "daily_" + field)
        marks = row.get("valuation_checks", {}).get("15:00", {})
        market_value = 0
        for pos in holdings.values():
            receipt = marks.get(pos["code"], {})
            if receipt.get("day") != session or receipt.get("price") is None:
                unavailable.append({"day": session, "code": pos["code"], "reason": "no_close_mark"})
                break
            market_value += pos["qty"] * receipt["price"]
        else:
            check(round(market_value, 2) == row.get("market_value"), session, "mark_value")
            marks_checked += len(holdings)
        if row.get("market_value") is None or row.get("equity") is None:
            check(False, session, "missing_valuation")
            previous_equity = None
            continue
        check(round(cash + row["market_value"], 2) == row["equity"], session, "equity")
        if previous_equity is not None:
            check(round(row["equity"] - previous_equity, 2) == row.get("daily_pnl"), session, "daily_pnl")
        previous_equity = row["equity"]

    check(cash == state["cash"], "account", "cash")
    positions = {p["id"]: p for p in state["positions"]}
    check(len(positions) == len(state["positions"]), "account", "duplicate_position")
    check(set(positions) == {o["position_id"] for o in orders}, "account", "position_ids")
    for key, position in positions.items():
        if position.get("closed_at"):
            check(key not in holdings and position.get("pnl") == realized[key], key, "closed_position")
        else:
            pos = holdings.get(key, {})
            check((pos.get("qty"), pos.get("cost"), pos.get("code")) ==
                  (position["shares"], position["cost"], position["code"]), key, "open_position")
    summary = order_ledger.selfcheck(state)
    check(summary["passed"], "account", "pnl_or_cash_chain")
    return dict(day=day, read_only=True, passed=not issues and not unavailable,
                daily_through=day, daily_checked=days_checked, closing_marks_checked=marks_checked,
                target_status=daily.get(day, {}).get("status"), current_account_asof=state.get("last_tick"),
                current_account=summary, ledger_rows=len(ledger),
                buys=sum(o["side"] == "buy" for o in orders),
                sells=sum(o["side"] == "sell" for o in orders),
                partial_exits=sum(o.get("action") == "reduce" for o in orders),
                issues=issues, unavailable=unavailable,
                scope="成交及账本核对至账户最新记录。每日核对至指定日，使用已存收盘估值凭据，未独立核对交易所原始行情。")


async def audit(day):
    async with engine.begin() as conn:
        await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        state = await conn.scalar(text("SELECT state FROM wb_sim_account WHERE id=1"))
        ledger = (await conn.execute(text("""
            SELECT order_id,trade_date,order_time,direction,code,price,quantity,
                   filled_qty,filled_price,filled_amount,status,remark
            FROM order_record WHERE account_id=1
        """))).mappings().all()
        rows = await conn.execute(text("""
            SELECT day, payload - 'decisions' - 'market' - 'hold_notes'
            FROM wb_sim_days WHERE day<=:day ORDER BY day
        """), {"day": day})
        daily = dict(rows.all())
    return reconcile(state, ledger, daily, day)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = asyncio.run(audit(args.day.isoformat()))
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
