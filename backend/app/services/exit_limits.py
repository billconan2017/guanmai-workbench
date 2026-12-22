"""Local, as-of price bands for an existing paper position only.

Only price limits are reusable. A price to sell at always comes from the live
quote, and paper_account.exit_blocker still makes the final fill checks.
"""
import asyncio
import csv
import os
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number, records, source_date, snapshot_records
from app.services.data_evidence import SH, quote_time
from app.services.limit_calculation import reference_limits

DEFAULT_ROOT = '/srv/guanmai/market/base/A股交易基础数据/涨跌停价格_每日更新'
MAIN = re.compile(r'(?:60[0135]|00[0123])\d{3}')


class LimitConflict(ValueError):
    """Contradictory bands must not be confused with a provider outage."""


def _price(value):
    n = number(value)
    if isinstance(value, bool) or n is None or not 0 < n < 1_000_000:
        return None
    tick = round(n, 2)
    return tick if tick > 0 and abs(tick - n) < 1e-8 else None


def _symbol(code):
    return code + ('.SH' if code.startswith('6') else '.BJ' if code.startswith(('4','8','92')) else '.SZ')


def _same_code(row, code):
    ids = [row[k] for k in ('code', 'dm', 'ii', 'full_code', 'ts_code') if row.get(k)]
    return (bool(ids) and all(v in (code, _symbol(code)) for v in ids)
            and row.get('jys', _symbol(code)[-2:]) == _symbol(code)[-2:])


def _same_session(value, now, max_age=None):
    t = quote_time(value)
    return bool(t and t.date() == now.date() and t <= now and
                (max_age is None or (now - t).total_seconds() <= max_age))


def _timely_band(r, code, day, received):
    stamp = str(r.get('t') or '')
    if source_date(stamp) != day or not _same_code({'code': code, **r}, code):
        return False
    if stamp not in (day, day.replace('-', '')) and not _same_session(stamp, received):
        return False
    return all(not r.get(s) or _same_session(r[s], received)
               for s in ('observed_at', 'quote_at', 'public_at'))


def check_remote(rows, code, day, now, quote):
    """Reject mismatched instruments, conflicting rows and future timestamps."""
    if not rows:
        return
    if any(not _timely_band(r, code, day, now) for r in rows):
        raise LimitConflict('wrong security or time')
    pairs = {(number(r.get('l')), number(r.get('h'))) for r in rows}
    if len(pairs) != 1:
        raise LimitConflict('multiple price bands')
    lower, upper = pairs.pop()
    if (not lower or not upper or not 0 < lower < upper
            or any(number(r['base']) != number(quote.get('yc')) for r in rows if r.get('base'))):
        raise LimitConflict('invalid bounds or base')


def _quote_ok(q, code, now):
    if not _same_code(q, code) or not _same_session(q.get('t'), now, 120):
        return False
    price, base, opening, high, low = [_price(q.get(k)) for k in ('p','yc','o','h','l')]
    change = number(q.get('pc'))
    return (None not in (price, base, opening, high, low, change)
            and (number(q.get('v')) or 0) > 0 and number(q.get('sf', 0)) == 0
            and low <= min(price, opening) <= max(price, opening) <= high
            and abs((price / base - 1) * 100 - change) <= .05)


def daily_file(code, day, now):
    """Do not make a late import or a file restored with old mtime look timely."""
    compact = day.replace('-', '')
    path = Path(os.environ.get('GUANMAI_LIMIT_ROOT', DEFAULT_ROOT)) / day[:7] / (
        '每日涨跌停价格_' + compact + '.csv')
    try:
        with path.open(encoding='utf-8-sig', newline='') as f:
            stat = os.fstat(f.fileno())
            received = datetime.fromtimestamp(max(stat.st_mtime, stat.st_ctime), SH)
            if not _same_session(received, now):
                return []
            found = [r for r in csv.DictReader(f) if r.get('股票代码') == _symbol(code)]
            after = os.fstat(f.fileno())
            if (len(found) != 1 or stat.st_mtime_ns != after.st_mtime_ns
                    or stat.st_ctime_ns != after.st_ctime_ns or stat.st_size != after.st_size):
                return []
    except (OSError, UnicodeError, csv.Error):
        return []
    row = found[0]
    if row.get('交易日期') != compact:
        return []
    return [dict(t=day, code=code, h=row.get('涨停价'), l=row.get('跌停价'),
                 base=row.get('昨日收盘价'), source='local_daily_file',
                 received_at=received.isoformat(), file=path.name)]


async def stored(code, day, previous, now):
    # A cached derivative cannot renew itself. Only the original intraday
    # cross-check may be reused, never its price or a copy of the verification.
    async with engine.connect() as conn:
        history = (await conn.execute(text("""
          SELECT id, api, fetched_at, status, payload FROM wb_evidence_history
          WHERE trade_date=:d AND api IN (:live, :history)
            AND fetched_at BETWEEN :start AND :asof
            AND (status='ready' OR (status='local' AND
                 payload->0->>'source'='local_close_snapshot_crosscheck'))
          ORDER BY fetched_at DESC, id DESC
        """), dict(d=day, live='paper_live_limits:'+code, history='limit_prices:'+code,
                   start=now.replace(hour=0, minute=0, second=0, microsecond=0),
                   asof=now))).mappings().all()
        close = await conn.scalar(text("""
          SELECT payload->'valuation_checks'->'15:00'->CAST(:code AS text)
          FROM wb_sim_days WHERE day=:previous
        """), dict(code=code, previous=previous))
    return history, close


def _receipts(history, code, day, now, quote, close):
    for h in history:
        if h['api'] not in ('paper_live_limits:'+code, 'limit_prices:'+code):
            continue
        received = quote_time(h.get('fetched_at'))
        if not _same_session(received, now):
            continue
        for r in records(h['payload']):
            if not _timely_band(r, code, day, received):
                continue
            if h.get('status','ready') not in ('ready','local') or r.get('source') in ('local_daily_file', 'local_limit_receipt'):
                continue
            if h.get('status') == 'local' or r.get('source') == 'local_close_snapshot_crosscheck':
                verified = quote_time(r.get('observed_at'))
                if (r.get('source') != 'local_close_snapshot_crosscheck' or not verified
                        or not close or not r.get('exit_only') or not r.get('listing_date')
                        or r.get('rule') != 'ordinary-mainland-2026' or not r.get('base')
                        or r.get('prior_day') != close.get('day')
                        or not _same_session(r.get('quote_at'), verified, 120)
                        or not _same_session(r.get('snapshot_at'), verified, 120)
                        or not _same_session(r.get('snapshot_received_at'), verified, 120)
                        or quote_time(r['snapshot_at']) > quote_time(r['snapshot_received_at'])
                        or _price(r.get('opening')) != _price(quote.get('o'))):
                    continue
            yield dict(t=day, code=code, h=r.get('h'), l=r.get('l'),
                       base=r.get('base',r.get('yc')), source='local_limit_receipt',
                       receipt_id=h['id'], received_at=received.isoformat(),
                       original_source=r.get('source') or 'kline_stop_price_history')


def _opening_identity(code, position, orders, day, calendar):
    for order in orders:
        if (not position.get('id') or order.get('side') != 'buy' or order.get('code') != code or
                order.get('position_id') != position.get('id') or
                source_date(order.get('at')) != position.get('buy_day')):
            continue
        proof = (order.get('evidence') or {}).get('limits') or {}
        listing = source_date(proof.get('listing_date'))
        if (listing and listing <= position['buy_day'] and proof.get('t') == position['buy_day']
                and not proof.get('exit_only') and len({v for v in calendar if listing <= v <= day}) >= 6):
            return listing
    return None


def resolve(code, day, now, quote, context, history, close, file_rows):
    """Return an exit-only row or no evidence. Neither stale prices nor a bare formula suffice."""
    ev, position, orders, calendar = context
    if (day != now.date().isoformat() or day not in calendar or not MAIN.fullmatch(code)
            or position.get('code') != code or position.get('closed_at')
            or position.get('valuation_blocked')
            or not position.get('buy_day') or not position['buy_day'] < day
            or not _quote_ok(quote, code, now)):
        return []
    name = position.get('name', '')
    if not name or name.upper().startswith(('S','N','C','XD','XR','DR')):
        return []
    ref = reference_limits(code, name, quote, day)
    if ref.get('status') != 'calculated':
        return []
    lower, upper, base = ref['lower'], ref['upper'], ref['base']
    item = ev.get('basic_stock_list', {})
    if item.get('status') != 'ready' or not _same_session(item.get('fetched_at'), now):
        return []
    names = {r.get('mc') or r.get('name') for r in records(item.get('payload')) if _same_code(r, code)}
    if names != {name}:
        return []
    proof = dict(t=day, code=code, base=base, h=upper, l=lower, exit_only=True,
                 quote_at=quote['t'], observed_at=now.isoformat(),
                 identity_at=quote_time(item['fetched_at']).isoformat())
    previous = max((d for d in calendar if d < day), default=None)
    if close and 'price' in close:
        checked = quote_time(close.get('checked_at'))
        bar, stamp = quote_time(close.get('bar_at')), quote_time(close.get('quote_at'))
        if (not previous or not checked or not bar or not stamp or not bar <= stamp <= checked <= now
                or close.get('day') != previous or close.get('session') != '15:00'
                or checked.date().isoformat() != previous or bar != quote_time(previous+' 15:00:00')
                or _price(close.get('price')) != base):
            return []
        proof.update(prior_checked_at=checked.isoformat(), prior_day=previous)
    else:
        close = None
    best = None
    for r in [*_receipts(history, code, day, now, quote, close), *file_rows]:
        if r.get('code') != code or r.get('t') != day or not _same_session(r.get('received_at'), now):
            continue
        if (_price(r['h']) != upper or _price(r['l']) != lower or
                (r.get('base') not in (None,'') and _price(r['base']) != base)):
            raise LimitConflict('inconsistent local bands')
        if best is None:
            best = r
    # Pool upper limits, if available, must agree even when a different source is down.
    from app.services.live_inputs import pool_limit_checks
    if any(_price(v['upper']) != upper for v in pool_limit_checks(code, ev, now)):
        raise LimitConflict('pool upper limit disagrees')
    if best:
        return [{**best, **proof}]

    # Last resort for established ordinary main-board holdings. Prior fills supply
    # identity only. Neither their bands nor the snapshot price are used to fill.
    listed = _opening_identity(code, position, orders, day, calendar)
    snap = ev.get('market_snapshot_all', {})
    fetched = quote_time(snap.get('fetched_at'))
    if (not listed or not close or snap.get('status') not in ('ready','local')
            or not _same_session(fetched, now, 120)):
        return []
    matches = [r for r in snapshot_records(snap.get('payload')) if r['code'] == code]
    if len(matches) != 1:
        return []
    other = matches[0]
    if (not _quote_ok(other, code, now) or quote_time(other['t']) > fetched
            or _price(other['yc']) != base or _price(other['o']) != _price(quote['o'])
            or _price(other['h']) > upper or _price(other['l']) < lower):
        return []
    return [dict(proof, source='local_close_snapshot_crosscheck', listing_date=listed,
                 snapshot_at=other['t'], snapshot_received_at=fetched.isoformat(),
                 opening=_price(other['o']), rule='ordinary-mainland-2026', rate_pct=ref['rate_pct'])]


async def lookup(code, day, now, quote, context):
    ev, position, orders, calendar = context
    previous = max((d for d in calendar if d < day), default=None)
    if not previous or not MAIN.fullmatch(code) or not _quote_ok(quote, code, now):
        return []
    (history, close), files = await asyncio.gather(
        stored(code, day, previous, now), asyncio.to_thread(daily_file, code, day, now))
    return resolve(code, day, now, quote, context, history, close, files)
