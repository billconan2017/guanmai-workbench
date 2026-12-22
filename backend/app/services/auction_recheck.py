"""Local, as-of diagnostics. Never update a receipt, an auction result or a watch list."""
from datetime import date, datetime, timedelta

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number
from app.services import fuyao_panels, market_session
from app.services.data_evidence import SH, quote_time
from app.services.market_panels import qualified_source
from app.services.selection_funnel import VERSION, observation_pool


def _at(day, hhmm):
    return datetime.fromisoformat(f'{day}T{hhmm}').replace(tzinfo=SH)


def _prices(rows, field, wanted):
    prices, conflicts = {}, set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('code'), str):
            continue
        code = row.get('code')
        price = number(row.get(field))
        if code not in wanted or not price or price < 0 or isinstance(row.get(field), bool):
            continue
        if code in prices and prices[code] != price:
            conflicts.add(code)
        prices[code] = price
    return {code: price for code, price in prices.items() if code not in conflicts}


def compare_finals(day, as_of, poll, youzi, panel):
    """Two final auction feeds only. Pre-match ordinary quotes are never substitutes."""
    start, stop = _at(day, '09:25'), _at(day, '09:30')
    codes = (poll or {}).get('codes') or []
    started = quote_time((poll or {}).get('started_at'))
    stopped = quote_time((poll or {}).get('stopped_at'))
    if (not codes or any(not isinstance(k, str) or len(k) != 6 or not k.isdigit() for k in codes)
            or len(set(codes)) != len(codes) or not started or not stopped
            or stopped.date() != start.date()
            or not _at(day, '09:15') <= started < start <= stopped <= as_of):
        return dict(state='missing', reason='no_stopped_poll', checked=0)
    wanted = set(codes)
    prices, receipts = {}, {}
    seen = quote_time(panel.get('received_at'))
    at = quote_time(panel.get('provider_at'))
    phase, status = panel.get('auction_phase'), panel.get('data_status')
    final = ((phase == 'final' and status == 'ready') or
             (status == 'final' and phase in ('matched', 'final')))
    if (panel.get('source') == 'fuyao' and panel.get('day') == day and final
            and panel.get('pool') == 'auction_poll' and panel.get('day_basis') == 'session_final'
            and seen and at and start <= at < stop and at <= seen <= as_of
            and (seen - at).total_seconds() <= 120):
        prices = _prices(panel.get('items') or [], 'auction_price', wanted)
        receipts['fuyao'] = dict(source_at=at.isoformat(), received_at=seen.isoformat(), count=len(prices))
    yz = {}
    for row in youzi:
        fetched = quote_time(row.get('fetched_at'))
        payload = row.get('payload')
        if (not fetched or not start <= fetched <= as_of or fetched.date() != start.date()
                or not isinstance(payload, dict)):
            continue
        items = [r for r in payload.get('rows') or [] if isinstance(r, dict)
                 and isinstance(r.get('code'), str) and r['code'] in wanted
                 and (t := quote_time(r.get('uptime'))) and start <= t < stop and t <= fetched]
        yz = _prices(items, 'price', wanted)
        if yz:
            receipts['youzi'] = dict(source_at=max(quote_time(r['uptime']) for r in items
                                                    if r.get('code') in yz).isoformat(),
                                     received_at=fetched.isoformat(), count=len(yz))
            break
    common = prices.keys() & yz.keys()
    different = [dict(code=k, fuyao=prices[k], youzi=yz[k]) for k in codes
                 if k in common and abs(prices[k] - yz[k]) > 1e-6]
    absent = [dict(code=k, missing=[s for s, data in (('fuyao', prices), ('youzi', yz)) if k not in data])
              for k in codes if k not in common]
    state = 'missing' if not common else 'partial' if absent else 'conflict' if different else 'verified'
    return dict(state=state, requested=len(codes), checked=len(common), matched=len(common)-len(different),
                mismatched=different, absent=absent, receipts=receipts, stopped_at=stopped.isoformat(),
                original_state=(poll.get('final_verification') or {}).get('state'))


async def _final(connection, day, as_of):
    poll = (await connection.execute(text("""
        SELECT codes, started_at, stopped_at, final_verification FROM wb_auction_poll_days
        WHERE trade_date=:day AND state='stopped' AND stopped_at<=:at
    """), dict(day=day, at=as_of))).mappings().first()
    if not poll:
        return dict(state='missing', reason='no_stopped_poll', checked=0)
    rows = (await connection.execute(text("""
        SELECT fetched_at, payload FROM wb_evidence_history
        WHERE trade_date=:day AND api='youzi_auction_snapshot' AND status='ready'
          AND fetched_at>=:start AND fetched_at<=:at ORDER BY fetched_at DESC, id DESC
    """), dict(day=day, start=_at(day, '09:25'), at=as_of))).mappings()
    return compare_finals(day, as_of, poll, rows, fuyao_panels.read('auction', day))


def compare_lhb(day, previous, cutoff, batch, history):
    """Replay the frozen receipts exactly. Only the LHB input may differ in the diagnostic."""
    from app.services.research import preparation_rows

    base = dict(source_day=previous, cutoff=cutoff.isoformat(), state='missing')
    frozen = quote_time((batch or {}).get('created_at'))
    body = (batch or {}).get('payload') or {}
    window = body.get('window') or {}
    if (not frozen or frozen.date().isoformat() != previous or frozen > cutoff
            or window.get('signal_date') != previous or window.get('buy_date') != day
            or body.get('rule') != VERSION):
        return dict(base, reason='frozen_batch_unverified')
    base['frozen_at'] = frozen.isoformat()
    receipts = {(r['api'], quote_time(r['fetched_at'])): r for r in history}
    sources = {s['api']: s for s in body.get('sources', [])}
    original = {}
    for api in ('stockpool_limit_up', 'stockpool_strong', 'lhb_daily'):
        ref = sources.get(api, {})
        ts = quote_time(ref.get('fetched_at'))
        row = receipts.get((api, ts))
        if (not ts or ts.date() != frozen.date() or ts > frozen or not row
                or row['status'] != ref.get('status')):
            return dict(base, reason='missing_frozen_receipt', api=api)
        if row['status'] in ('ready', 'local'):
            original[api] = row

    def pool(evidence):
        return observation_pool(preparation_rows(evidence))['rows']

    codes = [r['code'] for r in body.get('rows', [])]
    if [r['code'] for r in pool(original)] != codes:
        return dict(base, reason='baseline_mismatch')
    base.update(frozen_count=len(codes), frozen_lhb=sources['lhb_daily']['status'])
    comparisons = []
    for row in history:
        ts = quote_time(row['fetched_at'])
        if (row['api'] != 'lhb_daily' or row['status'] != 'ready' or not ts
                or not frozen < ts <= cutoff or ts >= _at(day, '09:15')):
            continue
        valid = qualified_source('lhb_daily', row['payload'], previous, ts)
        if not valid:
            continue
        rows = pool({**original, 'lhb_daily': {**row, 'payload': valid}})
        revised_codes = {r['code'] for r in rows}
        comparisons.append(dict(received_at=ts.isoformat(), lhb_rows=len(valid), count=len(rows),
                                added=[r['code'] for r in rows if r['code'] not in codes],
                                removed=[code for code in codes if code not in revised_codes]))
    return dict(base, state='late_receipts' if comparisons else 'no_late_receipts', comparisons=comparisons)


async def _preopen(connection, day, previous, as_of):
    cutoff = min(as_of, _at(day, '09:15'))
    batch = (await connection.execute(text("""
        SELECT created_at, payload FROM wb_paper_batches
        WHERE trade_date=:prev AND phase='review' AND created_at<=:cutoff
    """), dict(prev=previous, cutoff=cutoff))).mappings().first()
    times = [t for s in batch['payload'].get('sources', []) if (t := quote_time(s.get('fetched_at')))] if batch else []
    if not times:
        return dict(state='missing', reason='no_frozen_sources', source_day=previous)
    history = (await connection.execute(text("""
        SELECT api, status, fetched_at, payload FROM wb_evidence_history
        WHERE trade_date=:prev AND api IN ('stockpool_limit_up','stockpool_strong','lhb_daily')
          AND (fetched_at=ANY(:times) OR (api='lhb_daily' AND fetched_at>:frozen))
          AND fetched_at<=:cutoff ORDER BY fetched_at, id
    """), dict(prev=previous, times=times, frozen=batch['created_at'], cutoff=cutoff))).mappings().all()
    return compare_lhb(day, previous, cutoff, batch, history)


async def report(day, as_of=None, *, section='all'):
    """No account access, upstream calls or writes. Times are Asia/Shanghai."""
    day = date.fromisoformat(day).isoformat()
    now = datetime.now(SH)
    at = quote_time(as_of) if as_of is not None else now
    if not at or at > now:
        raise ValueError('invalid as_of')
    at = min(at, _at(day, '00:00') + timedelta(days=1, microseconds=-1))
    out = dict(day=day, as_of=at.isoformat(), diagnostic_only=True)
    calendar = await market_session.stored_calendar()
    session = market_session.session_state(day, calendar)
    if not session['is_trade_day']:
        return dict(out, state=session['state'])
    previous = max((d for d in calendar if d < day and date.fromisoformat(d).weekday() < 5), default=None)
    async with engine.connect() as connection:
        await connection.execute(text('SET TRANSACTION READ ONLY'))
        await connection.execute(text("SET LOCAL statement_timeout='3s'"))
        if section in ('all', 'final'):
            out['delayed_verification'] = (await _final(connection, day, at)
                                           if at >= _at(day, '09:25') else dict(state='not_due'))
        if section in ('all', 'preopen'):
            out['late_lhb'] = (await _preopen(connection, day, previous, at)
                               if previous else dict(state='missing', reason='no_previous_session'))
    return out
