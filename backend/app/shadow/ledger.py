"""Pure, prospective one-name paper ledger. No I/O, no broker or primary account.

The caller persists the returned state and per-day report together. Signals are
already verified by signals.collect. Position packets are keyed by code, with
quote, limits and received_at. All observation clocks use Shanghai local time.
"""
from copy import deepcopy
from datetime import timedelta
import re

from app.liangmai.parsing import number
from app.services import dynamic_entry, exit_limits, paper_account as paper, paper_periods
from app.services.data_evidence import SH, quote_time
from app.shadow import leadership

STRATEGIES = ('正式池双验', '正式竞价回踩', '龙头首阴')
EARLIEST = dict(zip(STRATEGIES, ('09:42', '09:51', '09:46')))
VERSION = 'shadow-single-v1'
CAPITAL = 10_000.0


def _book(cash):
    return dict(cash=cash, equity=cash, opening_equity=cash, positions=[], orders=[],
                peak_equity=cash, risk_peak=cash, stale_codes=[], blocked=None)


def initial():
    """Start once. New trading dates do not reset cash or seed a new position."""
    rules = dict(paper.RULES, version=dynamic_entry.VERSION, allocation=paper_periods.SINGLE,
                 initial_cash=CAPITAL, max_positions=1, daily_entries=1, max_weight=1.,
                 max_exposure=1., management=dict(version=paper.MANAGEMENT_VERSION,
                 effective_at='2000-01-01T00:00:00+08:00', tranche_weight=1.))
    return dict(**_book(CAPITAL), version=VERSION, rules=rules, day=None, last_tick=None,
                decisions=[], settled=False, observer=None, pause=dict(active=False, hard=False),
                recover_peak=None, total_triggers={name: 0 for name in STRATEGIES},
                total_observed={name: 0 for name in STRATEGIES})


def held_codes(state):
    return [p['code'] for b in (state, state.get('observer')) if b
            for p in b['positions'] if not p.get('closed_at')]


def _same_day(value, day):
    stamp = quote_time(value)
    return stamp if stamp and stamp.date().isoformat() == day else None


def _price(v):
    p = number(v)
    return p if not isinstance(v, bool) and p and 0 < p < 100000 and p == round(p, 2) else None


def _signal_error(x, day, now):
    code, strategy = x.get('code'), x.get('strategy')
    if (x.get('formal', True) is not True or not isinstance(code, str) or not re.fullmatch(r'(?:00|60)\d{4}', code)
            or not x.get('name') or strategy not in STRATEGIES
            or type(x.get('rank')) is not int or x['rank'] <= 0):
        return '代码、策略或原始顺位无效'
    trigger = x.get('trigger') or {}
    if strategy==STRATEGIES[2]:
        board=trigger.get('board') or {}
        peer=board.get('peer_check') or {}
        observed=_same_day(peer.get('at'),day)
        if (not leadership.verified(board,code,day) or peer.get('confirmed') is not True
                or not observed or observed.strftime('%H:%M')!='09:45' or not peer.get('batch')):
            return '未核实板块领先身份或当日同行承接'
    q, received, at, signal = [_same_day(v, day) for v in
                              (x.get('quote'), x.get('received'), x.get('at'), trigger.get('signal_at'))]
    if not (q and received and at and signal and signal < q <= received <= at <= now
            and now - q <= timedelta(seconds=55)
            and EARLIEST[strategy] <= q.strftime('%H:%M') <= now.strftime('%H:%M') < '11:30'):
        return '验价迟到或时间异常，不补单'
    p, lots = _price(x.get('price')), number(x.get('lots'))
    if not p or not lots or lots <= 0 or isinstance(x.get('lots'), bool):
        return '量价不可核'
    stop = x.get('limits') or {}
    observed = _same_day(stop.get('observed_at'), day)
    low, high, prev = [_price(stop.get(k)) for k in ('l', 'h', 'base')]
    if (not observed or observed > at or stop.get('exit_only') or not all((low, high, prev))
            or not low < prev < high or not low < p < high):
        return '当日可买限价证据不足'
    try:
        exit_limits.check_remote([stop], code, day, at, {'yc': prev})
    except exit_limits.LimitConflict:
        return '限价与标的不匹配'
    return ''


def _packet(position, packet, now):
    """Reject stale or future receipts. A bad price band can never authorise an exit."""
    code = position['code']
    day = now.date().isoformat()
    q = packet.get('quote') or {}
    src = _same_day(q.get('t'), day)
    received = _same_day(packet.get('received_at'), day)
    last = quote_time(position['mark_at'])
    if not (src and received and src <= received <= now and src >= last
            and (paper.fresh(q, now) or src.hour >= 15)
            and (number(q.get('v')) or 0) > 0 and number(q.get('sf', 0)) == 0
            and _price(q.get('p')) and _price(q.get('yc'))
            and exit_limits._same_code(q, code) and not paper.quote_range_issue(q, number(q['p']))):
        return {}
    limits = packet.get('limits') or []
    if isinstance(limits, dict):
        limits = [limits]
    try:
        exit_limits.check_remote(limits, code, day, now, q)
    except exit_limits.LimitConflict:
        limits = []
    return dict(quote={**q, 't': src.isoformat(), 'received_at': received.isoformat()},
                limits=limits)


def _mark(book):
    book['equity'] = round(book['cash'] + sum(p['shares'] * p['mark'] for p in book['positions']), 2)
    book['peak_equity'] = max(book['peak_equity'], book['equity'])
    book['risk_peak'] = max(book['risk_peak'], book['equity'])


def _manage(book, rules, now, calendar, packets):
    """Use the existing pure transition for T+1, price checks and staged sales only."""
    book.update(stale_codes=[], blocked=None)
    if not book['positions']:
        return None
    pos, = book['positions']
    code = pos['code']
    packet = _packet(pos, packets.get(code) or {}, now)
    # Supply only this open lot, not a persistent account or its entry candidates.
    scratch = dict(rules=rules, positions=[pos], orders=[], gates={}, cash=book['cash'],
                   peak_equity=book['risk_peak'], open_day=now.date().isoformat(),
                   opening_equity=book['opening_equity'])
    updated, summary = paper.advance(scratch, now, calendar, [], {code: packet}, {})
    lot, = updated['positions']
    book['positions'] = [] if lot.get('closed_at') else [lot]
    book['cash'] = updated['cash']
    for order in updated['orders']:
        assert order['side'] == 'sell'
        order.update(simulation=True, strategy=pos['strategy'],
                     id=f"{pos['id']}:{order['action']}", closed_pnl=lot.get('pnl'))
        book['orders'].append(order)
    if book['positions'] and (not packet or summary['stale_codes'] or lot.get('valuation_blocked')):
        book['stale_codes'] = [code]
    if summary['decisions']:
        book['blocked'] = summary['decisions'][0]
    _mark(book)
    return lot if lot.get('closed_at') else None


def valid_breadth(b, day):
    """A raw single-batch receipt for 09:40, or the caller's already verified rollup."""
    if not b or not day or type(b.get('up')) is not int or type(b.get('n')) is not int:
        return False
    if (b.get('ok', True) is not True or b.get('accepted', True) is not True
            or not 0 <= b['up'] <= b['n'] or b['n'] < 4500
            or b.get('day', day) != day or b.get('t', '09:40') != '09:40'):
        return False
    cut = quote_time(day + ' 09:40:00')
    end = cut + timedelta(seconds=55)
    if 'asof' not in b:
        seen = _same_day(b.get('received_at'), day)
        return bool(b.get('day') == day and b.get('t') == '09:40' and seen and cut <= seen <= end)
    first, last, seen = [_same_day(b.get(k), day) for k in ('first','last','observed')]
    checked = _same_day(b.get('received_at'), day) if 'received_at' in b else end
    pct = number(b.get('pct'))
    return bool(first and last and seen and checked and b.get('batch') and b.get('ok') is True
                and quote_time(b.get('asof')) == cut and cut-timedelta(minutes=1) < first <= last <= cut
                and last <= seen <= checked <= end and pct is not None
                and abs(pct-100*b['up']/b['n']) < 1e-7)


def _pause_or_resume(s, now, calendar, breadth, closed):
    day, pause = s['day'], s['pause']
    if closed and paper.drawdown_breached(s['equity'], s['risk_peak'], s['rules']['drawdown_pause']):
        hard = s['recover_peak'] is not None
        s['pause'] = dict(active=True, since=day, peak=s['peak_equity'], hard=hard, won_day=None,
                          reason='未收复峰值再次暂停，等待人工复核' if hard else '等待影子完整平仓盈利')
        s['observer'] = None if hard else _book(s['cash'])
        return
    if not pause['active'] or pause['hard'] or not pause['won_day'] or pause['won_day'] >= day:
        return
    previous = max((d for d in calendar if d < day), default=None)
    b = breadth or {}
    if not valid_breadth(b, previous) or 2*b['up'] <= b['n']:
        pause['reason'] = '等待上个交易日 09:40 上涨家数过半'
        return
    pause.update(active=False, resumed=day, breadth=deepcopy(b), reason='影子净盈利且昨日广度通过')
    s.update(observer=None, risk_peak=s['cash'], recover_peak=pause['peak'])


def _buy(book, rules, x, now):
    code, day = x['code'], x['day']
    if book['positions']:
        return '已有持仓'
    today = [o for o in book['orders'] if o['at'][:10] == day]
    if any(o['side'] == 'buy' for o in today):
        return '当日已开仓'
    if any(o['code'] == code for o in today):
        return '同日已卖该股'
    if today and quote_time(x['quote']) < quote_time(today[-1]['at']):
        return '验价时资金尚未释放'
    if paper.drawdown_breached(book['cash'], book['opening_equity'], rules['daily_loss_pause']):
        return '当日亏损暂停'
    price = float(x['price'])
    qty = paper_periods.lot_size_for_budget(book['cash'], price, code, rules)
    if not qty:
        return '可用现金不足一手及费用'
    if qty > float(x['lots']):
        return '超出验价分钟成交量的1%'
    gross = round(qty * price, 2)
    fee = paper.costs(gross, 'buy', rules)
    cost = round(gross + fee, 2)
    book['cash'] = round(book['cash'] - cost, 2)
    ref = day + ':' + str(x['id'])
    common = dict(code=code, name=x['name'], signal_id=x['id'], strategy=x['strategy'],
                  price=price, shares=qty)
    book['positions'].append(dict(**common, id=ref, buy_day=day, bought_at=now.isoformat(),
                                  mark=price, mark_at=x['quote'], cost=cost, high_water=price,
                                  rule=rules['version']))
    book['orders'].append(dict(**common, side='buy', action='open', position_id=ref,
                               simulation=True, id=ref+':open', at=now.isoformat(),
                               quote_at=x['quote'], received_at=x['received'], fees=fee,
                               cash_after=book['cash'], reason=x.get('reason') or x['strategy'],
                               rank=x['rank'], evidence=dict(gate=deepcopy(x.get('trigger')),
                                                            limits=deepcopy(x['limits']))))
    _mark(book)
    return ''


def _entries(s, now, signals, blocked=None):
    day = s['day']
    seen = {r['signal_id'] for r in s['decisions']}
    def priority(x):
        stamp = quote_time(x.get('quote')) or now
        rank = x.get('rank')
        return stamp, rank if type(rank) is int else 0, str(x.get('code')), str(x.get('strategy'))
    for x in sorted(signals, key=priority):
        ident = str(x.get('id') or '')
        if not ident or ident in seen or x.get('day') != day:
            continue
        seen.add(ident)
        strategy = x.get('strategy')
        log = dict(signal_id=ident, strategy=strategy, code=x.get('code'), name=x.get('name'),
                   quote_at=x.get('quote'), at=now.isoformat(), rank=x.get('rank'))
        issue = _signal_error(x, day, now)
        if issue:
            s['decisions'].append(dict(**log, state='invalid', reason=issue))
            continue
        s['total_triggers'][strategy] += 1
        # Supplied by the live caller only. No file reads, replay-time lookups
        # or changes to position management. This covers the pause observer too.
        warning = (blocked or {}).get(x['code'])
        if warning:
            label = '买入前核验：' if warning.get('source') == 'entry_preflight' else '公告风险：'
            s['decisions'].append(dict(**log, state='blocked', reason=label+warning['reason'],
                                       disclosure=deepcopy(warning)))
            continue
        paused = s['pause']
        if paused['active']:
            state, reason = 'paused', paused['reason']
            if s['observer'] and not paused['won_day'] and paused['since'] < day:
                issue = _buy(s['observer'], s['rules'], x, now)
                state, reason = ('blocked', issue) if issue else ('observed', '暂停期观察买入')
                if not issue:
                    s['total_observed'][strategy] += 1
        else:
            issue = _buy(s, s['rules'], x, now)
            state, reason = ('blocked', issue) if issue else ('bought', '单仓已买入')
        s['decisions'].append(dict(**log, state=state, reason=reason))


def _comparison(s, cumulative):
    results = []
    for name in STRATEGIES:
        orders = [o for o in s['orders'] if o['strategy'] == name and
                  (cumulative or o['at'][:10] == s['day'])]
        sells = [o for o in orders if o['side'] == 'sell']
        closed = [o['closed_pnl'] for o in sells if o['action'] == 'close']
        decisions = [r['state'] for r in s['decisions'] if r['strategy'] == name and r['state'] != 'invalid']
        wins = sum(p > 0 for p in closed)
        results.append(dict(strategy=name, triggered=s['total_triggers'][name] if cumulative else len(decisions),
                            buys=len(orders)-len(sells), closed=len(closed), wins=wins,
                            losses=sum(p < 0 for p in closed), flat=closed.count(0),
                            open=sum(p['strategy'] == name for p in s['positions']),
                            realized_pnl=round(sum(o['pnl'] for o in sells), 2) if sells else None,
                            closed_pnl=round(sum(closed), 2) if closed else None,
                            win_rate=round(100*wins/len(closed), 2) if closed else None,
                            observer_buys=s['total_observed'][name] if cumulative else decisions.count('observed')))
    return results


def _report(s):
    day = s['day']
    orders = [o for o in s['orders'] if o['at'][:10] == day]
    obs = s['observer']
    stale = bool(s['stale_codes'])
    return deepcopy(dict(day=day, asof=s['last_tick'], cash=s['cash'], equity=s['equity'],
                         market_value=round(s['equity']-s['cash'], 2), initial_cash=CAPITAL,
                         daily_pnl=None if stale else round(s['equity']-s['opening_equity'], 2),
                         return_pct=None if stale else round((s['equity']/CAPITAL-1)*100, 4),
                         positions=s['positions'], orders=orders, decisions=s['decisions'],
                         blocked=s['blocked'], stale_codes=s['stale_codes'], pause=s['pause'],
                         observer=obs, settled=s['settled'], strategies=_comparison(s, False),
                         cumulative_strategies=_comparison(s, True), peak_equity=s['peak_equity'],
                         status='已结算' if s['settled'] else '估值待核验' if stale else
                         '暂停中' if s['pause']['active'] else '持仓中' if s['positions'] else '空仓'))


def advance(state, now, calendar, signals=(), packets=None, breadth=None, *, settle=False, blocked=None):
    """Return independent JSON state and current report. Never settle a stale closing mark."""
    if state.get('version') != VERSION:
        raise ValueError('不接受其他账户的状态')
    if now.tzinfo is None:
        raise ValueError('影子账户时间必须带时区')
    now = now.astimezone(SH)
    day = now.date().isoformat()
    days = sorted(set(calendar))
    s = deepcopy(state)
    last = quote_time(s.get('last_tick'))
    if day not in days or now.weekday() >= 5 or (last and now < last) or (s['day'] == day and s['settled']):
        return s, _report(s)
    if day != s['day']:
        s.update(day=day, decisions=[], settled=False, opening_equity=s['equity'])
        if s['observer']:
            s['observer']['opening_equity'] = s['observer']['equity']
    s['last_tick'] = now.isoformat()
    closed = _manage(s, s['rules'], now, days, packets or {})
    if s['observer']:
        result = _manage(s['observer'], s['rules'], now, days, packets or {})
        if result and result['pnl'] > 0:
            s['pause'].update(won_day=day, won_pnl=result['pnl'], reason='影子已盈利，等待次日核验广度')
    _pause_or_resume(s, now, days, breadth, closed)
    _entries(s, now, signals, blocked)
    if settle and now.hour >= 15:
        for book in (s, s['observer']):
            if book:
                for p in book['positions']:
                    if p['mark_at'][:10] != day or p['mark_at'][11:16] < '15:00':
                        book['stale_codes'] = [p['code']]
        s['settled'] = not s['stale_codes'] and not (s['observer'] or {}).get('stale_codes')
        if s['settled'] and s['recover_peak'] is not None and s['equity'] >= s['recover_peak']:
            s['recover_peak'] = None
    return s, _report(s)
