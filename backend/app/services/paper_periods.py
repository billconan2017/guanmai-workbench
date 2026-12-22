"""Flat-account cutovers. Previous periods retain their original local order indices."""
from copy import deepcopy

SINGLE = 'single-cash-v1'


def for_day(state, day):
    """Select the account and its [start, end) business dates for a historical read."""
    current, end = state, '9999-12-31'
    while current and current.get('prior_account') and day < current['period_from']:
        end, current = current['period_from'], current['prior_account']
    return current, (current or {}).get('period_from', ''), end


def all_periods(state):
    while state:
        yield state
        state = state.get('prior_account')


def new_single_period(previous, now):
    """Start once from a reconciled, flat account. No historical trading or daily resets."""
    from app.services.order_ledger import selfcheck
    if previous['rules'].get('allocation') == SINGLE:
        raise ValueError('万元单仓已经启用，不能重复初始化')
    if previous.get('prior_account'):
        raise ValueError('已存在其他历史周期')
    day = now.date().isoformat()
    if any((previous.get(key) or '')[:10] >= day for key in ['started_at', 'last_tick', 'open_day']):
        raise ValueError('不能跨越当日账户记录')
    check = selfcheck(previous)
    if not check['passed'] or check['open_positions']:
        raise ValueError('账户未核平或仍有未平仓股票')
    rules = deepcopy(previous['rules'])
    cash = 10_000
    rules.update(initial_cash=cash, allocation=SINGLE, allocation_at=now.isoformat(),
                 max_positions=1, max_weight=1.0, max_exposure=1.0, daily_entries=1)
    if rules.get('management'):
        rules['management']['tranche_weight'] = 1.0
    return dict(started_at=now.isoformat(), period_from=day, prior_account=previous,
                rules=rules, cash=cash, peak_equity=cash, opening_equity=cash,
                positions=[], orders=[], gates={}, last_tick=None)


def lot_size_for_budget(cash, price, code, rules):
    from app.services.paper_account import costs
    qty = int(round(cash * 100)) // max(1, round(price * 100 * 100)) * 100
    minimum = 200 if code.startswith(('688', '689')) else 100
    while qty >= minimum:
        gross = round(qty * price, 2)
        if round(gross + costs(gross, 'buy', rules), 2) <= cash:
            return qty
        qty -= 100
    return 0
