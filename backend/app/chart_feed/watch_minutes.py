"""Incremental, display-only minute repair for active symbol leases.

The watch can progress when the full-market breaker is open. Use only the
shared gateway. Never copy sampled quotes or carry-forwards into native bars.
"""
import asyncio
from datetime import timedelta

from app.liangmai import attempt_budget
from app.liangmai.bucket import foreground_chart
from app.liangmai.client import liangmai
from app.services import quote_calibrate
from app.services.data_evidence import quote_time
from .market_minutes import _add_live, _optional
from .validation import validate_session

API = 'kline_vip_history'
# Standby on a real upstream fault. The vendor catalog has exactly one other
# native 1m transport: kline_vip_history itself (kline_history advertises no
# interval=1 and answers 500 for it, verified 2026-12-14 across symbols,
# sessions and lt). A second VIP turn still recovers transient stalls; a dead
# upstream is reported honestly, never filled from a non-native source.
FALLBACK_API = 'kline_vip_history'


def next_window(cutoff, known, last_failed=None):
    """One bounded window per pass. Rotate past a stubborn older hole."""
    spans = quote_calibrate.missing_ranges(cutoff, known)
    if not spans:
        return []
    tail = max(spans, key=lambda span: span[-1])
    if not known or tail[-1] > max(known):
        # A delayed last print must not monopolize every retry as the clock
        # advances. Use one turn for a separate older gap, then retry the tail.
        if last_failed and any(t.isoformat()==last_failed for t in tail) and len(spans)>1:
            return next(span[:60] for span in spans if span is not tail)
        return tail[-60:]
    return next((s[:60] for s in spans if s[0].isoformat()!=last_failed), spans[0][:60])


async def request(code, slots, active, api=API, *, budget=None):
    watched = attempt_budget.watched_chart.set(active)
    priority = foreground_chart.set(active)
    # 整日单发（240/241根）实测可达3.4s+排队，13s硬预算会误杀；
    # 归档战役传大预算，前台/校准维持13s不变。
    outer = 13 if budget is None else budget
    inner = 10 if budget is None else max(10, budget - 3)
    try:
        # One wire path for user requests, recovery, and ordinary calibration.
        async with asyncio.timeout(outer):
            return await liangmai.chart_request(api, quote_calibrate.minute_request(code, api, slots),
                                                timeout=inner, on_attempt=None)
    except TimeoutError:
        return dict(ok=False, code='timeout')
    finally:
        foreground_chart.reset(priority)
        attempt_budget.watched_chart.reset(watched)


def decode(code, day, slots, response, received, api=API):
    data = response.get('data')
    bars = quote_calibrate.repair_rows(code, api, data, received, slots, day=day)
    rows = []
    for r in bars:
        stamp = quote_time(r['minute'])
        rows.append(dict(code=code, date=day, frequency='1m', time=stamp.strftime('%Y-%m-%d %H:%M:%S'),
                         open=r['open'], high=r['high'], low=r['low'], close=r['price'],
                         amount_yuan=r['amount'], volume_lots=r['volume_lots'], source=api))
    return validate_session(code, day, '1m', rows, now=received)


async def repair(store, code, day, clock, *, active, until=None, follow=False, last_failed=None):
    """Fill holes idempotently. An expired watch only finishes its prior window."""
    now = clock()
    if now.date().isoformat() != day or now.weekday() >= 5:
        raise ValueError('仅补当日分时')
    # Allow five seconds for a completed native bar to be published.
    cutoff = (now - timedelta(seconds=5)).replace(second=0, microsecond=0)
    if not (active or follow):
        if not until or until.date() != now.date():
            raise ValueError('缺少补采截止时刻')
        cutoff = min(cutoff, until)
    existing, calibrated = await asyncio.gather(
        asyncio.to_thread(store.read_frequency, code, day, '1m'),
        _optional(quote_calibrate.read_minutes([code], day, now)))
    present = {quote_time(r['time']) for r in existing}
    target = set(quote_calibrate.due_minutes(cutoff))
    candles = {}
    # Do not skip repair merely because an unusable calibration exists.
    _add_live(candles, code, now, {t.strftime('%H:%M') for t in target}, (), calibrated.get(code, []))
    present.update(quote_time(r['time']) for r in candles.values())
    present.intersection_update(target)
    result = dict(changed=0, deferred=None, failure=None, retry=0, last_failed=None)
    slots = next_window(cutoff, present, last_failed)
    if slots and clock().date() == now.date():
        tail = slots[-1] == max(target)
        reply = await request(code, slots, active and tail)
        received = clock()
        used_api = API
        if not reply.get('ok'):
            meta = reply.get('_meta') or {}
            if str(reply.get('code')) == '429' and meta.get('remoteCalls') == 0 and meta.get('budgetScope'):
                result['deferred'] = '分时补采等待本地额度'
                result['retry'] = int(meta.get('retryAfterSeconds') or 5)
            else:
                # One standby turn on a real upstream fault, never on a local
                # quota refusal. Same window, same validation, same session.
                standby = await request(code, slots, active and tail, api=FALLBACK_API)
                if standby.get('ok'):
                    reply, used_api, received = standby, FALLBACK_API, clock()
                else:
                    result['failure'] = '原生分钟暂不可用'
        if reply.get('ok'):
            batch = decode(code, day, slots, reply, received, api=used_api)
            if not batch.rows:
                result['failure'] = '本次未收到所需的原生分钟'
            else:
                from app.services.merge_sources import publish_native
                await publish_native(code,day,batch.rows,received)
                result['changed'] = await asyncio.to_thread(store.upsert, batch, missing_only=True)
                present.update(quote_time(r['time']) for r in batch.rows)
        if result['failure']:
            result['last_failed'] = slots[0].isoformat()
        elif tail and not result['deferred'] and slots[-1] not in present:
            result['last_failed'] = slots[-1].isoformat()
    remaining = sorted(target - present)
    result.update(repair_until=cutoff.isoformat() if remaining else None,
                  missing_native=len(remaining),
                  first_gap=remaining[0].isoformat() if remaining else None,
                  latest=max(present).strftime('%Y-%m-%d %H:%M:%S') if present else None,
                  observed=len(present))
    return result
