"""Read-only attribution of actual simulated fills at a dated account snapshot.

A partial sale realizes only its allocated cost. Daily gain includes the
change in the remaining inventory value; the sum of sell P&L alone does not.
No prices or classifications are fetched from today's market.
"""
import asyncio
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import sqlite3

from sqlalchemy import text

from app.chart_feed.local_daily import _unified
from app.database import engine
from app.liangmai.parsing import source_date
from app.services import decision_outcome, order_ledger, paper_account
from app.services.data_evidence import SH, quote_time


def _num(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _money(value):
    return float(round(value, 2)) if value is not None else None


def _sum(values):
    result = Decimal(0)
    for v in values:
        if v is None:
            return None
        result += v
    return result


def _minus(a, b):
    return a - b if a is not None and b is not None else None


def _missing(day, reason):
    return dict(day=day, status='missing', as_of=None, reason=reason, gaps=[reason],
                daily=None, total=None, positions=[], groups=[], holding=[], setups=[],
                exits=[], stocks=[], obstacles=[], series=[], ledger=None, execution=None)


def _dated(raw, cutoff):
    stamp = quote_time(raw)
    return stamp if stamp and stamp.date() == cutoff.date() and stamp <= cutoff else None


def _entry(order, signal, at):
    ev = order.get('evidence') or {}
    gate = ev.get('gate') or {}
    origin = ev.get('selection')
    strategy, industry = None, None
    if (signal and signal.get('code') == order['code'] and _dated(signal.get('created_at'), at)
            and signal.get('trade_date', at.date().isoformat()) == at.date().isoformat()):
        strategy = signal.get('strategy')
        source = signal.get('evidence') or {}
        origin = source.get('origin') or origin
        row = source.get('row') or {}
        if row.get('code', order['code']) == order['code']:
            industry = row.get('industry')
    setup = gate.get('setup_name') if _dated(gate.get('at'), at) else None
    labels = {'intraday-strength-v1':'盘中强势', 'prospective':'前晚观察', 'auction':'竞价筛选'}
    return dict(position_id=str(order['position_id']), code=order['code'], name=order.get('name'),
                source=labels.get(origin, '来源未记录'), setup=setup, strategy=strategy,
                industry=industry, rule_version=ev.get('rule_version'), entry_at=at.isoformat(),
                exit_at=None, exit_reason=None, shares=0, cost=Decimal(0), fees=Decimal(0),
                realized=Decimal(0), fills=[], gross_flow=Decimal(0))


def _execution_evidence(position, order, at, signal, matched, gaps):
    """Audit the recorded snapshot. A quote fill does not prove an order was submitted."""
    day = at.date().isoformat()
    buy = order['side'] == 'buy'
    prior_buys = [f for f in position['fills'] if f['side'] == 'buy' and f['at'][:10] == day]
    sellable = paper_account.sellable_shares({
        'buy_day': position['entry_at'][:10], 'shares': position['shares'],
        'last_buy_day': day, 'last_buy_shares': sum(f['shares'] for f in prior_buys)
    }, day)
    if not buy and order['shares'] > sellable:
        gaps.append(f"{day} {order['code']} 卖出超过当时可卖数量")
    signal_ok = None
    if buy:
        signal_ok = bool(signal and signal['code'] == order['code'] and
                         signal.get('trade_date', day) == day and _dated(signal.get('created_at'), at))
        if not signal_ok:
            gaps.append(f"{day} {order['code']} 买入信号未核实")
    q = (order.get('evidence') or {}).get('quote') or {}
    stamp = _dated(order.get('quote_at'), at)
    quote_matches = bool(stamp and _dated(q.get('t'), at) == stamp)
    quote_price = _num(q.get('p')) if quote_matches else None
    quote_fresh = paper_account.fresh(q, at) if quote_matches else None
    if not quote_fresh or quote_price != _num(order['price']):
        gaps.append(f"{day} {order['code']} 成交报价或时效待核")
    # The model records a trigger bar and a price fill. Never relabel the
    # order_record mirror's price field as independent submission evidence.
    order_price = _num(order.get('order_price'))
    return dict(signal_matched=signal_ok, ledger_matched=matched, sellable_before=sellable,
                shares_before=position['shares'], quote_price=_money(quote_price),
                quote_fresh=quote_fresh, quote_at=stamp.isoformat() if stamp else None,
                quote_age_seconds=round((at - stamp).total_seconds(), 2) if stamp else None,
                order_price=_money(order_price), order_delta=_money(_minus(_num(order['price']), order_price)))


def _execution_summary(rows, gaps):
    legs = [f for p in rows for f in p['fills']]
    signals = Counter(str(f['signal_id']) for f in legs if f['side'] == 'buy' and f['signal_id'] is not None)
    duplicates = sorted(k for k, n in signals.items() if n > 1)
    if duplicates:
        gaps.append('同一买入信号出现多笔成交，需核查')
    return dict(actions=dict(Counter(f['action'] for f in legs)), buy_signals=len(signals),
                duplicate_signals=duplicates, matched_signals=sum(f['signal_matched'] is True for f in legs),
                trigger_prices=sum(f['trigger_price'] is not None for f in legs),
                order_prices=sum(f['order_price'] is not None for f in legs),
                fresh_quotes=sum(f['quote_fresh'] is True for f in legs),
                stale_quotes=sum(f['quote_fresh'] is False for f in legs),
                max_quote_age_seconds=max((f['quote_age_seconds'] for f in legs
                                           if f['quote_age_seconds'] is not None), default=None))


def _fill(position, order, order_key, at, evidence, gaps):
    buy = order['side'] == 'buy'
    shares = int(order['shares'])
    before = position['shares']
    price, fees = _num(order['price']), _num(order.get('fees'))
    amount = round(price * shares, 2)
    pnl = _num(order.get('pnl')) if not buy else None
    if fees is None:
        gaps.append(f"{order['code']} 成交缺少费用")
    action = ('open' if before == 0 else 'add') if buy else ('close' if before == shares else 'reduce')
    position['fees'] = _sum((position['fees'], fees))
    position['gross_flow'] += -amount if buy else amount
    position['shares'] += shares if buy else -shares
    basis = None
    if buy:
        position['cost'] = _sum((position['cost'], amount, fees))
    else:
        # Keep the rounding of the original settlement, including odd-lot reductions.
        basis = position['cost']
        if action == 'close':
            position.update(exit_at=at.isoformat(), exit_reason=order.get('reason'))
        elif basis is not None:
            basis = Decimal(str(round(float(basis) * shares / before, 2)))
        if pnl is None or pnl != _minus(_minus(amount, fees), basis):
            gaps.append(f"{order['code']} 卖出盈亏与成本待核")
        position['cost'] = _minus(position['cost'], basis)
        position['realized'] = _sum((position['realized'], pnl))
    ev = order.get('evidence') or {}
    if (ev.get('cost_basis') is not None and _num(ev['cost_basis']) != basis or
            ev.get('remaining_shares') is not None and ev['remaining_shares'] != position['shares'] or
            order.get('action') and order['action'] != action):
        gaps.append(f"{order['code']} 成交动作、成本或剩余股数不符")
    gate, sector = ev.get('gate') or {}, ev.get('sector') or {}
    market = ev.get('market') or {}
    bar = gate.get('bar') or {}
    gate_at = _dated(gate.get('at'), at)
    bar_at = _dated(bar.get('t'), at)
    # Both the bar end and actual receipt, when supplied, must precede the fill.
    if (gate_at and bar_at and bar_at <= gate_at and
            (not bar.get('observed_at') or _dated(bar['observed_at'], gate_at))):
        trigger = _num(bar.get('c'))
    else:
        trigger = None
    if not _dated(sector.get('at'), at):
        sector = {}
    if market.get('snapshot_updated_at') and not _dated(market['snapshot_updated_at'], at):
        market = {}
    position['fills'].append(dict(
        at=at.isoformat(), order_id=order_key, side=order['side'], action=action,
        shares=shares, shares_after=position['shares'], price=float(price), fees=_money(fees),
        cost_basis=_money(basis), **evidence,
        pnl=_money(pnl), reason=order.get('reason'), signal_id=order.get('signal_id'),
        trigger_at=bar_at.isoformat() if trigger is not None else None,
        trigger_price=_money(trigger), price_delta=_money(_minus(price, trigger)),
        breadth_pct=_money(_num(market.get('breadth_pct'))),
        sector_count=_money(_num(sector.get('sector_count'))),
        seal_rate=_money(_num(sector.get('seal_rate'))), amount=_money(amount),
        cash_after=_money(_num(order.get('cash_after'))), cost_after=_money(position['cost'])))
    return -amount if buy else amount, fees, pnl


def _mark(position, snapshot, at, live):
    if not position['shares']:
        return Decimal(0), None, None
    code = position['code']
    if code in (snapshot.get('stale_codes') or []):
        return None, None, None
    mark = ((snapshot.get('valuation_checks') or {}).get('15:00') or {}).get(code) or {}
    stamp = _dated(mark.get('quote_at'), at)
    value = _num(mark.get('price'))
    seen = _dated(mark.get('checked_at'), at)
    if not stamp or not seen or stamp > seen:
        # The mutable position is only admissible for this exact account day.
        row = live.get(position['position_id']) or {}
        stamp = _dated(row.get('mark_at'), at)
        value = _num(row.get('mark'))
        if row.get('shares') != position['shares'] or row.get('code') != code or row.get('closed_at'):
            return None, None, None
    if not stamp or value is None or value <= 0:
        return None, None, None
    return value * position['shares'], float(value), stamp.isoformat()


def _performance(closed):
    results = [p['net'] for p in closed]
    if any(v is None for v in results):
        return dict(closed=len(results), wins=None, losses=None, win_rate=None)
    wins = sum(v > 0 for v in results)
    return dict(closed=len(results), wins=wins, losses=sum(v < 0 for v in results),
                win_rate=round(100 * wins / len(results), 1) if results else None)


def _groups(positions, label):
    grouped = defaultdict(list)
    for p in positions:
        grouped[label(p) or '未记录'].append(p)
    out = []
    for key, group in grouped.items():
        money = {k:_money(_sum(_num(p[k]) for p in group)) for k in
                 ('net','fees','realized','unrealized','gross','daily_net')}
        out.append(dict(label=key, count=len(group), **money,
                        **_performance([p for p in group if p['exit_at']])))
    return out


def _follow_up(positions, calendar, day, now):
    """Post-hoc close-to-close context only, never passed to the account replay.

    Use the same local qfq revision and suspension checks as daily_review._next_close,
    loading one compatible set per code. The exchange calendar, not available
    bars, fixes each offset, so a suspension cannot shift T+1 to T+2.
    """
    today = now.date().isoformat()
    days = sorted(d for d in calendar if d <= day and (d < today or
                  (d == today and now.hour >= 15)))
    indices = {d: i for i, d in enumerate(days)}
    cache = {}
    for p in positions:
        p['follow_up'] = []
        if not p['exit_at']:
            continue
        code, start = p['code'], p['exit_at'][:10]
        index = indices.get(start)
        for offset in (1, 2, 3, 5, 10):
            item = dict(offset=offset, day=None, change_pct=None, status='pending')
            p['follow_up'].append(item)
            if index is None:
                if start < today or now.hour >= 15:
                    item['status'] = 'missing'
                continue
            if index + offset >= len(days):
                continue
            end = days[index + offset]
            item.update(day=end, status='missing')
            if code not in cache:
                # A bulk history repair can arrive later. Only the close dates
                # are bounded here; this is not decision-time signal evidence.
                cutoff = date.fromisoformat(days[-1]) + timedelta(days=1)
                try:
                    revision, meta = _unified(code, cutoff.isoformat())
                    blocked = meta.get('suspended', set())
                    cache[code] = {r['t']: _num(r.get('c')) for r in revision[0]
                                   if r['t'] in indices and r['t'] not in blocked} if revision else {}
                except (OSError, ValueError, sqlite3.Error, TypeError, KeyError):
                    cache[code] = {}
            opening, closing = cache[code].get(start), cache[code].get(end)
            if opening and opening > 0 and closing and closing > 0:
                item.update(change_pct=round(float(100 * (closing / opening - 1)), 4), status='ready')


def _obstacles(day, snapshot, orders, reviews, gates):
    at = quote_time(snapshot['asof'])
    rows = {}
    def group(side, code, reason, stamp, kind):
        key = side, reason, kind
        item = rows.setdefault(key, dict(side=side, reason=reason, kind=kind, count=0,
                                         codes=[], last_at=None))
        item['count'] += 1
        if code not in item['codes']:
            item['codes'].append(code)
        if stamp and (not item['last_at'] or quote_time(stamp) > quote_time(item['last_at'])):
            item['last_at'] = quote_time(stamp).isoformat()

    signals = {str(d['signal_id']): d for d in snapshot.get('decisions', []) if d.get('signal_id') is not None}
    audit = []
    for review in reviews:
        stamp = _dated(review['asof'], at)
        if not stamp:
            continue
        checks = []
        for d in review['decisions']:
            code = d.get('code')
            if not code:
                continue
            if d.get('signal_id') is None and d.get('state') == 'blocked':
                group('sell', code, d.get('reason') or '卖出受阻', stamp, 'blocked')
            elif str(d.get('signal_id')) in signals and signals[str(d['signal_id'])]['code'] == code:
                checks.append(d)
        if checks:
            audit.append(dict(asof=stamp.isoformat(), decisions=checks))
    for key, d in signals.items():
        matching = [o for o in orders if o['code'] == d['code']]
        verdict = decision_outcome.derive(day, key, now=at, orders=matching, gates=gates, day_decision=d,
                                          audit_decisions=audit, summary_at=snapshot['asof'])
        if verdict['kind'] not in ('bought','pending'):
            group('buy', d['code'], verdict['reason'], verdict['as_of'], verdict['kind'])
    return sorted(rows.values(), key=lambda o: -o['count'])


def _ledger_match(row, order):
    if not row:
        return False
    try:
        remark = json.loads(row['remark'])
        gross = round(float(order['price']) * order['shares'], 2)
        return (row['direction'] == order['side'] and row['code'] == order['code'] and
                row['trade_date'] == quote_time(order['at']).date().isoformat() and
                quote_time(row['order_time']) == quote_time(order['at']) and
                row['status'] == 'filled' and row['filled_qty'] == order['shares'] and
                row['filled_amount'] == int(round(gross)) and _num(remark['gross_yuan']) == _num(gross) and
                str(remark.get('position_id')) == str(order['position_id']) and
                str(remark.get('signal_id')) == str(order.get('signal_id')) and
                _num(row['filled_price']) == _num(order['price']) and
                _num(remark['fees']) == _num(order.get('fees')) and
                _num(remark.get('cash_after')) == _num(order.get('cash_after')) and
                _num(remark.get('pnl')) == _num(order.get('pnl')))
    except (KeyError, ValueError, TypeError):
        return False



def _calculate(day, account, history, sessions, signals, reviews, ledger, now):
    """Replay recorded cash legs, never entry/exit rules. Work on new dictionaries."""
    snapshots = {s['day']: s for s in history if s.get('day','') <= day and
                 (at := quote_time(s.get('asof'))) and at <= now and at.date().isoformat() == s['day']}
    if day not in snapshots:
        return _missing(day,'未留该交易日账户快照')
    asof = quote_time(snapshots[day]['asof'])
    initial = _num((account.get('rules') or {}).get('initial_cash'))
    if initial is None:
        return _missing(day, '未记录期初资金')
    fills, orders, checks = defaultdict(list), [], set()
    gaps = []
    for i, order in enumerate(account.get('orders') or []):
        at = quote_time(order.get('at'))
        if not at:
            return _missing(day, '存在缺少时间戳的成交流水')
        if at > asof:
            continue
        d = at.date().isoformat()
        if d not in snapshots or at > quote_time(snapshots[d]['asof']):
            return _missing(day, f'{d} 成交缺少对应日结，无法对账')
        if (not order.get('position_id') or not order.get('code') or order.get('side') not in ('buy','sell')
                or type(order.get('shares')) is not int or order['shares'] <= 0
                or (_num(order.get('price')) or 0) <= 0):
            return _missing(day, f'{d} 成交缺少有效关联或价格数量')
        oid = order_ledger.order_id(order,i)
        if _ledger_match(ledger.get(oid), order):
            checks.add(oid)
        fills[d].append((at,oid,order))
        orders.append(order)
    ledger_ok = len(checks) == len(orders) == len(ledger)
    if not ledger_ok:
        gaps.append('成交流水与订单索引未核平')
    live = {}
    if account.get('open_day') == day == now.date().isoformat():
        live = {str(p['id']):p for p in account.get('positions') or [] if not p.get('closed_at')}
    prior = max((d for d in snapshots if d < day), default=None)
    positions, series = {}, []
    expected_cash = initial
    previous_mv = prev_float = Decimal(0)
    all_gross_cash = all_fees = all_realized = Decimal(0)
    touched = set()
    for d, snapshot in sorted(snapshots.items()):
        stamp = quote_time(snapshot['asof'])
        gross_cash = fees = realized = Decimal(0)
        buys = 0
        for at, oid, order in sorted(fills[d],key=lambda item: item[0]):
            key = str(order['position_id'])
            if key not in positions and order['side'] == 'buy':
                positions[key] = _entry(order,signals.get(str(order.get('signal_id'))),at)
            p = positions.get(key)
            if (not p or p['code'] != order['code'] or p['exit_at']
                    or (order['side'] == 'sell' and order['shares'] > p['shares'])):
                return _missing(day, f'{d} {order["code"]} 持仓与成交流水不符')
            evidence = _execution_evidence(p, order, at, signals.get(str(order.get('signal_id'))), oid in checks, gaps)
            flow, charge, pnl = _fill(p, order, oid, at, evidence, gaps)
            fees = _sum((fees,charge))
            gross_cash += flow
            if order['side'] == 'buy':
                buys += 1
            else:
                realized = _sum((realized,pnl))
            p['fills'][-1].update(cash_before=_money(expected_cash), cash_delta=_money(_minus(flow, charge)))
            expected_cash = _minus(_sum((expected_cash,flow)),charge)
            if expected_cash != _num(order.get('cash_after')):
                gaps.append(f'{d} 成交后现金待核')
            if d == day:
                touched.add(key)
        all_fees = _sum((all_fees, fees))
        all_realized = _sum((all_realized,realized))
        all_gross_cash += gross_cash
        mv = _num(snapshot.get('market_value'))
        cash, equity = _num(snapshot.get('cash')), _num(snapshot.get('equity'))
        if None in (mv,cash,equity) or cash != expected_cash or _sum((cash,mv)) != equity:
            gaps.append(f'{d} 账户现金或市值未核平')
        remaining_cost = _sum(p['cost'] for p in positions.values() if p['shares'])
        floating = _minus(mv,remaining_cost)
        value_before = previous_mv
        gross = _sum((gross_cash,_minus(mv,value_before)))
        net = _minus(gross,fees)
        change = _minus(floating,prev_float)
        diff = _minus(net,_num(snapshot.get('daily_pnl')))
        if (diff != 0 or _sum((realized,change)) != net or
                snapshot.get('realized_pnl') is not None and _num(snapshot['realized_pnl']) != realized):
            gaps.append(f'{d} 日结盈亏待核')
        closed = []
        # Dated marks for the two endpoints are sufficient for per-stock
        # day attribution. Never substitute a later exit or an intraday high.
        if d == day or d == prior:
            mark_values = []
            for key, p in positions.items():
                mark_value, mark, mark_at = _mark(p,snapshot,stamp,live if d == day else {})
                mark_values.append(mark_value)
                gross_p = _sum((p['gross_flow'],mark_value))
                pnl = _minus(gross_p,p['fees'])
                if d == prior:
                    p['opening_net'] = pnl
                    continue
                p.update(gross=_money(gross_p), net=_money(pnl), mark=mark, mark_at=mark_at,
                         daily_net=_money(_minus(pnl,p.get('opening_net',Decimal(0)))),
                         unrealized=_money(_minus(mark_value,p['cost'])))
                if p['exit_at'] and p['exit_at'][:10] == day:
                    closed.append(p)
            if _sum(mark_values) != mv:
                gaps.append(f'{d} 持仓逐股估值缺失或市值不符')
        if snapshot.get('positions') is not None and snapshot['positions'] != sum(bool(p['shares']) for p in positions.values()):
            gaps.append(f'{d} 持仓数与账户不符')
        if snapshot.get('stale_codes'):
            gaps.append(f'{d} 存在滞后估值')
        series.append(dict(day=d,as_of=stamp.isoformat(),equity=_money(equity),cash=_money(cash),
                           market_value=_money(mv),gross=_money(gross),fees=_money(fees),net=_money(net),
                           realized=_money(realized),unrealized=_money(change),difference=_money(diff),
                           buys=buys,sells=len(fills[d])-buys,fills=len(fills[d])))
        previous_mv, prev_float = mv, floating
    rows = []
    for key, p in positions.items():
        first, last = p['entry_at'][:10], (p['exit_at'] or day)[:10]
        p['holding_days'] = (sum(first < session <= last for session in sessions)
                             if first in sessions and last in sessions else None)
        if p['holding_days'] is None:
            gaps.append(f"{p['code']} 持有期日历未核实")
        p['fees'], p['realized'], p['cost'] = (_money(p[k]) for k in ('fees','realized','cost'))
        p['traded_today'] = key in touched
        p.pop('gross_flow')
        p.pop('opening_net',None)
        rows.append(p)
    rows.sort(key=lambda p:p['fills'][-1]['at'],reverse=True)
    cumulative = _sum((all_gross_cash,mv))
    net = _minus(cumulative,all_fees)
    difference = _minus(net,_minus(equity,initial))
    if difference != 0 or _sum((all_realized,floating)) != net:
        gaps.append('累计盈亏待核')
    total = dict(initial_cash=_money(initial),gross=_money(cumulative),net=_money(net),
                 fees=_money(all_fees),realized=_money(all_realized),unrealized=_money(floating),
                 buys=sum(r['buys'] for r in series),sells=sum(r['sells'] for r in series),fills=len(orders),
                 equity=_money(equity),cash=_money(cash),market_value=_money(mv),difference=_money(difference),
                 **_performance([p for p in rows if p['exit_at']]))
    daily = dict(series[-1], **_performance(closed))
    execution = _execution_summary(rows, gaps)
    return dict(day=day, as_of=asof.isoformat(), status='partial' if gaps else 'ready',
                gaps=list(dict.fromkeys(gaps)), reason=gaps[0] if gaps else None, daily=daily,total=total,
                ledger=dict(consistent=ledger_ok,rows=len(ledger),matched=len(checks)),
                execution=execution, positions=rows,series=series, groups=_groups(rows,lambda p:p['source']),
                setups=_groups(rows,lambda p:p['setup']),
                stocks=_groups(rows,lambda p:p['code']),
                holding=_groups(rows,lambda p:f"{p['holding_days']} 日" if p['holding_days'] is not None else None),
                exits=_groups([p for p in rows if p['exit_at']],lambda p:p['exit_reason']),
                obstacles=_obstacles(day,snapshots[day],orders,reviews,account.get('gates',{})),
                basis=dict(net='已实现加未实现，费用含原账本滑点压力',daily='已实现加浮盈变动',
                           holding='首次建仓日为第 0 日，按交易日计至清仓或估值日',
                           trigger='触发K线收盘价仅供比对，委托价未记录时留空',
                           follow_up='清仓日与后续交易日前复权收盘对照，可含后补日线，不计模拟盈亏',
                           obstacles='入场按未成交信号，卖出按受阻检查轮次'))


async def report(day: str):
    if date.fromisoformat(day) > datetime.now(SH).date():
        return _missing(day,'不能查询未来账户')
    async with engine.begin() as conn:
        await conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        from app.services.paper_periods import for_day
        state = await conn.scalar(text('SELECT state FROM wb_sim_account WHERE id=1'))
        account, period_start, _ = for_day(state, day)
        if not account:
            return _missing(day,'模拟账户未生成')
        history = (await conn.execute(text("""
            SELECT CASE WHEN day=:day THEN payload ELSE payload - 'decisions' END
            FROM wb_sim_days WHERE day>=:period_start AND day<=:day ORDER BY day
        """),dict(day=day,period_start=period_start))).scalars().all()
        if not history or history[-1].get('day') != day:
            return _missing(day,'未留该交易日账户快照')
        cutoff = quote_time(history[-1].get('asof'))
        if not cutoff or cutoff.date().isoformat()!=day or cutoff>datetime.now(SH):
            return _missing(day,'账户时间未核实')
        bound = dict(day=day, at=cutoff)
        signal_ids = [int(o['signal_id']) for o in account.get('orders') or []
                      if str(o.get('signal_id','')).isdigit() and (stamp:=quote_time(o.get('at'))) and stamp<=cutoff]
        signals = (await conn.execute(text("""
            SELECT id,code,trade_date,created_at,strategy,evidence FROM wb_paper_signals
            WHERE id=ANY(:ids) AND trade_date<=:day AND created_at<=:at
        """),dict(bound,ids=signal_ids))).mappings().all() if signal_ids else []
        ledger = (await conn.execute(text("""
            SELECT order_id,trade_date,order_time,code,direction,filled_qty,filled_price,filled_amount,status,remark
            FROM order_record WHERE account_id=1 AND trade_date>=:period_start AND trade_date<=:day AND order_time<=:local
        """),dict(day=day,period_start=period_start,local=cutoff.replace(tzinfo=None)))).mappings().all()
        calendars = (await conn.execute(text("""
            SELECT DISTINCT ON (left(trade_date,4)) payload FROM wb_evidence_history
            WHERE api='basic_trade_calendar' AND status IN ('ready','local')
              AND jsonb_typeof(payload)='array' AND trade_date<=:day AND fetched_at<=:at
            ORDER BY left(trade_date,4), fetched_at DESC, id DESC
        """),bound)).scalars().all()
        reviews = (await conn.execute(text("""
            SELECT a.payload->>'asof' AS asof,
              (SELECT jsonb_agg(to_jsonb(d)) FROM jsonb_to_recordset(a.payload->'decisions')
                d(signal_id text, code text, state text, reason text, signal_issue text,
                  window_closed boolean, terminal_at text)
                WHERE d.signal_id IS NOT NULL OR d.state='blocked') AS decisions
            FROM wb_sim_audit a WHERE a.day=:day AND a.created_at<=:at ORDER BY a.id
        """),bound)).mappings().all()
    calendar = {d for dates in calendars for raw in dates if (d:=source_date(raw)) and d<=day}
    now = datetime.now(SH)
    result = _calculate(day, account, history, calendar, {str(r['id']): r for r in signals},
                        [r for r in reviews if r['decisions']], {r['order_id']: r for r in ledger}, now)
    if result['positions']:
        await asyncio.to_thread(_follow_up, result['positions'], calendar, day, now)
    return result
