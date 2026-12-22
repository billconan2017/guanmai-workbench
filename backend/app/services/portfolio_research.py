"""Deterministic cash-constrained research; never grants execution permission."""
from collections import Counter
from math import isfinite

from app.services.strict_replay import parse_asof


def fee(value, sell=False):
    return max(5., value * .0003) + value * (.00001 + (.0005 if sell else 0))


def quantity(code, price, budget):
    minimum, step = (200, 1) if code.startswith('688') else (100, 100)
    q = int(budget / price) // step * step
    while q >= minimum and q * price + fee(q * price) > budget:
        q -= step
    return q if q >= minimum else 0


def simulate(candidates, bars, calendar, start, end, hold, slip=.001, exit_rule=None, *, as_of=None, known_days=None):
    days = [d for d in calendar if start <= d <= end]
    # Hard execution boundary: a strict caller passes as_of; no entry, mark or
    # exit may physically happen on a session whose close is past it. Deferred
    # exits stay open (and 'complete' stays False) instead of using future bars.
    exec_days = days
    if as_of is not None:
        exec_days = [d for d in days if parse_asof(f'{d}T15:00:00+08:00') <= as_of]
    # Knowledge boundary: a day is executable only if its bar was provably
    # received by the decision deadline. known_days maps day -> set(codes)
    # with trusted receipts; the full calendar/bars/end may extend past the
    # cutoff, but nothing beyond it is ever marked or executed for that code.
    if known_days is not None:
        exec_days = [d for d in exec_days if d in known_days]
    cash = 100000.; positions = {}; closed = []; curve = []; skips = Counter(); problems = Counter()
    byday = {}
    for r in candidates:
        if start <= r['day'] <= end:
            byday.setdefault(r['day'], []).append(r)
    peak = cash; drawdown = 0.
    for i, day in enumerate(days):
        executable = day in exec_days
        # Morning cash excludes proceeds from this day's closing exits.
        nav = cash + sum(p['q'] * p['mark'] for p in positions.values())
        for r in sorted(byday.get(day, []), key=lambda x: (-x['score'], x['code'])):
            code = r['code']
            if not executable: skips['beyond_asof'] += 1; continue
            if i + hold >= len(days): skips['segment_boundary'] += 1; continue
            if code in positions: skips['already_held'] += 1; continue
            if len(positions) >= 5: skips['position_limit'] += 1; continue
            ref = r['entry_price']
            if not isfinite(ref) or ref <= 0: skips['invalid_entry'] += 1; continue
            price = ref * (1 + slip)
            q = quantity(code, price, min(cash, nav * .2, 20000.))
            if not q: skips['insufficient_cash_or_lot'] += 1; continue
            cost = q * price + fee(q * price); cash -= cost
            positions[code] = dict(q=q, cost=cost, entry=day, entry_index=i, reference=ref, peak=ref, due=i+hold, reason='fixed_deadline', mark=ref, previous=None, uncertain=False)
        for code, p in list(positions.items()):
            if not executable or (known_days is not None and code not in known_days.get(day, ())):
                # Past the execution deadline, or this code's bar for the day
                # was not provably received: no marking, no exits. The
                # position stays open with its last known mark (deferred).
                problems['beyond_asof_open' if not executable else 'unreceived_mark_open'] += 1; continue
            b = bars.get(code, {}).get(day)
            if not b or not all(isfinite(b.get(k, float('nan'))) and b[k] > 0 for k in ('o','h','l','c','pc')) or not b['l'] <= min(b['o'],b['c']) <= max(b['o'],b['c']) <= b['h']:
                p['uncertain'] = True; problems['missing_or_invalid_mark'] += 1; continue
            if p['previous'] is not None and abs(b['pc']-p['previous']) > .021:
                p['uncertain'] = True; problems['corporate_action_or_gap'] += 1
            p['previous'] = b['c']; p['mark'] = b['c']
            if exit_rule and i < p['due'] and not p['uncertain']:
                p['peak']=max(p['peak'],b['c'])
                preceding=[d for d in calendar if d<=day][-5:]
                # MA window: every constituent close must itself be known at
                # the decision deadline (event_time AND knowledge_time). A
                # future or unreceived close never feeds the average; the
                # window degrades to ma_data_missing instead of look-ahead.
                if known_days is not None and any(code not in known_days.get(d, ()) for d in preceding):
                    ma=None
                else:
                    history=[bars.get(code,{}).get(d) for d in preceding]
                    ma=sum(x['c'] for x in history)/5 if len(history)==5 and all(x and isfinite(x.get('c',float('nan'))) and x['c']>0 for x in history) else None
                    if ma is not None and any(abs(n['pc']-p0['c'])>.021 for p0,n in zip(history,history[1:])):ma=None
                reason=exit_signal(b['c'],p['reference'],p['peak'],ma,i-p['entry_index'],exit_rule)
                if reason:
                    p['due']=min(p['due'],i+1);p['reason']=reason
            if i < p['due'] or p['uncertain']: continue
            floor = .805 if code.startswith(('300','301','688')) else .905
            if b.get('v',0) <= 0 or b['c'] <= b['pc'] * floor or (b['h']==b['l'] and b['c'] <= b['pc']):
                problems['exit_deferred_limit_or_suspension'] += 1; continue
            value = p['q'] * b['c'] * (1-slip); proceeds = value-fee(value,True); cash += proceeds
            closed.append(dict(code=code,entry=p['entry'],exit=day,held=i-p['entry_index'],reason=p['reason'],pnl=round(proceeds-p['cost'],2),net_pct=round((proceeds/p['cost']-1)*100,4)))
            del positions[code]
        nav = cash + sum(p['q']*p['mark'] for p in positions.values()); peak=max(peak,nav); drawdown=min(drawdown,(nav/peak-1)*100)
        curve.append(dict(day=day,nav=round(nav,2),cash=round(cash,2),positions=len(positions)))
    return dict(return_pct=round((nav/100000-1)*100,3) if days else 0,max_drawdown_pct=round(drawdown,3),closed=len(closed),win_rate=round(sum(r['pnl']>0 for r in closed)/len(closed)*100,2) if closed else None,entry_days=len({r['entry'] for r in closed}),open_positions=len(positions),complete=not positions and not any(problems[k] for k in ('missing_or_invalid_mark','corporate_action_or_gap')),skips=dict(skips),problems=dict(problems),curve=curve,trades=closed)


def exit_signal(close, entry, peak, ma5, held, rule):
    # Signals use completed closes only; the simulator executes next session's close.
    if close/entry-1<=-.05:return 'close_loss_5'
    if held<2:return None
    if ma5 is None:return 'ma_data_missing'
    if close<ma5:return 'close_below_ma5'
    if rule=='ma5_trail8' and close/peak-1<=-.08:return 'close_giveback_8'
    return None
