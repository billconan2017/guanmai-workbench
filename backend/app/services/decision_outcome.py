"""Read-only decision outcomes for the dynamic primary strategy.

Pure derivation shared by the backend execution desk and (by contract) the
frontend: every verdict is derived from same-day recorded evidence only.
Nothing here writes, re-judges, backfills fills, or terminates a signal that
was still legitimately waiting inside its window.

Evidence precedence (all timestamps Asia/Shanghai, target trading day only):
1. A real same-day buy order matched by signal id  -> bought (always wins).
2. A recorded same-day terminal verdict (frozen gate / expired_missing,
   terminal_at on the target day)                   -> classified as recorded.
3. While the morning window is still open for the target day, the newest
   same-day decision keeps its original state       -> pending for waiting.
4. After the window ends, a leftover waiting row is classified from the last
   valid same-day in-window audit round (09:35 <= asof < 11:30) for that
   signal; the closing wb_sim_days summary may lack signal_issue, so it is
   only a fallback. missing_bars -> data_gap, not_strong -> setup; anything
   without usable evidence stays unknown, never a fabricated failure.

Frontend reuse contract: this module is the single classification authority.
The frontend should render `decision_outcome.kind/reason` as delivered by
GET /execution-desk instead of re-deriving verdicts; if a client-side mirror
is ever needed, port `classify_state` (a pure function over
state/signal_issue/terminal flags) with the exact same mapping below and the
same evidence precedence — never infer a failure from missing evidence.
"""
from app.services.data_evidence import SH, quote_time

KINDS = ('bought', 'data_gap', 'setup', 'blocked', 'other', 'pending', 'unknown')
WINDOW_OPEN, WINDOW_CLOSE = '09:35', '11:30'
WAITING_STATES = ('waiting', 'pre')
# States that carry an explicit recorded verdict and are never re-interpreted.
VERDICT_STATES = {'risk': 'blocked', 'filtered': 'other', 'rejected': 'other',
                  'missed': 'other', 'not_entered': 'other'}


def in_entry_window(stamp):
    """True only for a real same-clock instant inside [09:35, 11:30)."""
    t = quote_time(stamp)
    return bool(t and WINDOW_OPEN <= t.strftime('%H:%M') < WINDOW_CLOSE)


def window_closed_for(day, now):
    """The dynamic morning window is over for `day` at Shanghai instant `now`."""
    t = quote_time(now)
    if not t:
        return False
    today = t.astimezone(SH).date().isoformat()
    return day < today or (day == today and t.strftime('%H:%M') >= WINDOW_CLOSE)


def classify_state(state, issue=None, terminal=False, closed=False):
    """Classify the evidence. Only derive() can verify a matching buy."""
    if state in VERDICT_STATES:
        return VERDICT_STATES[state]
    if state == 'confirmed':
        return 'other' if terminal or closed else 'pending'
    if state in WAITING_STATES and not (closed or terminal):
        return 'pending'
    if state == 'expired' or state in WAITING_STATES:
        return {'missing_bars': 'data_gap', 'not_strong': 'setup',
                'too_fast': 'setup', 'window': 'other'}.get(issue, 'unknown')
    return 'unknown'


def _valid(stamp, day, observed):
    t = quote_time(stamp)
    return bool(t and t.date().isoformat() == day and (not observed or t <= observed))


def _audit_decision(records, key, day, observed):
    """Take the latest matching in-window evidence, even after delayed inserts."""
    latest = None
    for row in records or ():
        at = row.get('asof')
        if not _valid(at, day, observed) or not in_entry_window(at):
            continue
        if latest and quote_time(at) <= quote_time(latest['asof']):
            continue
        for item in row.get('decisions') or ():
            if str(item.get('signal_id')) == key:
                latest = {**item, 'asof': at}
                break
    return latest


def derive(day, signal_id, *, now=None, orders=None, gates=None,
           day_decision=None, audit_decisions=None, summary_at=None):
    """Read-only outcome for a signal. Never replace the recorded decision."""
    observed = quote_time(now)
    closed = window_closed_for(day, now)
    key = str(signal_id)
    for order in orders or ():
        if (order.get('side') == 'buy' and str(order.get('signal_id')) == key
                and _valid(order.get('at'), day, observed)):
            return dict(kind='bought', reason=order.get('reason') or '已按当时报价模拟买入',
                        closed=True, recorded_state='bought', as_of=order['at'])
    gate = (gates or {}).get(key) or {}
    if gate.get('state') == 'expired' and _valid(gate.get('terminal_at'), day, observed):
        return dict(kind=classify_state('expired', gate.get('issue'), terminal=True),
                    reason=gate.get('reason') or '当日终态已记录', closed=True,
                    recorded_state='expired', as_of=gate['terminal_at'])

    decision = day_decision or {}
    stamp = decision.get('terminal_at') or decision.get('at') or decision.get('asof') or summary_at
    if str(decision.get('signal_id', key)) != key or (stamp and not _valid(stamp, day, observed)):
        decision, stamp = {}, None
    state = decision.get('state')
    if closed and not decision.get('terminal_at') and state not in ('expired', 'bought'):
        audit = _audit_decision(audit_decisions, key, day, observed)
        if audit and (not decision or state in WAITING_STATES or state == audit.get('state')):
            decision, stamp = audit, audit['asof']
    state = decision.get('state') or 'waiting'
    terminal = bool(decision.get('terminal_at') or decision.get('window_closed') or state == 'expired')
    kind = classify_state(state, decision.get('signal_issue'), terminal=terminal, closed=closed)
    reason = decision.get('reason')
    if state == 'bought':
        reason = '未核对到同日模拟买单'
    if not reason:
        reason = '等待本轮早盘核验' if kind == 'pending' else '当日缺少可核验的判定证据'
    return dict(kind=kind, reason=reason, closed=closed or terminal,
                recorded_state=state, as_of=stamp)
