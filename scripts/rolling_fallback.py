"""Read-only THS batch comparison for a bounded list of missing stock codes.

The official prices/snapshot timestamp is the latest time in a batch, not
a timestamp for each security. Never convert it to a tick, a breadth sample,
an execution input, or a fabricated minute. No persistence beyond shared quota.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import math

import httpx

from app.adapters import fuyao
from app.chart_feed.local_minutes import _archived_calendar
from app.liangmai.sampling_window import sampling_window

URL = 'https://fuyao.aicubes.cn/api/a-share/prices/snapshot'
MAX_CODES = 20
MAX_DELAY = 120  # Reject late batches even for a comparison-only display.


def _now():
    return datetime.now(fuyao.SH)


def _open(at):
    sessions, verified = _archived_calendar()
    return (at.year in verified and at.date().isoformat() in sessions
            and sampling_window(at) is not None)


def _number(x):
    return type(x) in (int, float) and math.isfinite(x)


def _same_date(obj, day):
    date_text = day.isoformat()
    midnight = int(datetime.combine(day, datetime.min.time(), fuyao.SH).timestamp() * 1000)
    return (obj.get('date_ms', midnight) == midnight
            and all(obj.get(key, date_text) in (date_text, date_text.replace('-', ''))
                    for key in ('date', 'trade_date')))


def _rows(data, symbols, day):
    rows = data['item']
    counts = Counter(r.get('thscode') for r in rows
                     if isinstance(r, dict) and isinstance(r.get('thscode'), str))
    valid = {}
    for row in rows:
        if not isinstance(row, dict) or not _same_date(row, day):
            continue
        symbol = row.get('thscode')
        if (not isinstance(symbol, str) or symbol not in symbols or counts[symbol] != 1
                or row.get('ticker') != symbol[:6]):
            continue
        p, v, a, pct, prev = (row.get(k) for k in (
            'last_price', 'volume', 'turnover', 'price_change_ratio_pct', 'prev_price'))
        if not all(map(_number, (p, v, a, pct))) or min(p, v, a) <= 0:
            continue
        if prev is not None and (not _number(prev) or prev <= 0 or abs((p/prev-1)*100-pct) > .05):
            continue
        valid[symbol] = dict(code=symbol[:6], price=p, volume_shares=v, amount_yuan=a,
                             pct=pct, source_at=None)
    return [valid[s] for s in symbols if s in valid]


def _parse(response, symbols, day, received, out):
    # Only structural labels can be logged. Provider messages may contain secrets.
    if response.status_code != 200:
        return dict(out, reason='http_error')
    body = response.json()
    if not isinstance(body, dict) or type(body.get('code')) is not int or body['code'] != 0:
        return dict(out, reason='provider_rejected')
    data = body.get('data')
    if not isinstance(data, dict) or not isinstance(data.get('item'), list):
        return dict(out, reason='invalid_payload')
    ms = data.get('timestamp')
    if type(ms) is not int or not 10**12 <= ms < 10**13:
        return dict(out, reason='invalid_batch_time')
    batch = datetime.fromtimestamp(ms/1000, fuyao.SH)
    out['batch_at'] = batch.isoformat()
    if received.date() != day or batch.date() != day or not _same_date(data, day):
        return dict(out, reason='wrong_date')
    if not _open(batch) or not _open(received) or batch.hour < 12 <= received.hour:
        return dict(out, reason='outside_session')
    if not 0 <= (received-batch).total_seconds() <= MAX_DELAY:
        return dict(out, reason='future_or_stale_batch')
    items = _rows(data, symbols, day)
    if not items:
        return dict(out, reason='no_valid_rows')
    complete = len(items) == len(symbols) == len(data['item'])
    return dict(out, status='ready' if complete else 'partial', items=items,
                reason='batch_time_only' if complete else 'partial_batch_time_only')


def sample(codes: list[str], now: datetime) -> dict:
    """One request at most. Use the caller's Shanghai day, actual wall time and local calendar."""
    out = dict(source='fuyao', status='missing', received_at=None, batch_at=None, items=[],
               fresh_eligible=False, execution_eligible=False, requests=0, reason=None)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return dict(out, reason='invalid_clock')
    now = now.astimezone(fuyao.SH)
    day = now.date()
    if (not isinstance(codes, list) or not 1 <= len(codes) <= MAX_CODES
            or any(not isinstance(c, str) or not c.isascii() for c in codes)):
        return dict(out, reason='invalid_codes')
    try:
        symbols = list(dict.fromkeys(fuyao.full_code(c) for c in codes))
    except ValueError:
        return dict(out, reason='invalid_codes')
    try:
        if day != _now().date() or not _open(now) or not _open(_now()):
            return dict(out, reason='outside_session')
        headers = {'X-api-key': fuyao._credential()}
        with httpx.Client(timeout=5.0, trust_env=False, follow_redirects=False) as client:
            with fuyao.quota('rolling_snapshot') as observe:
                started = _now()
                if started.date() != day or not _open(started):
                    return dict(out, reason='outside_session')
                out['requests'] = 1
                response = client.get(URL, params={'thscodes': ','.join(symbols)}, headers=headers)
                received = _now()
                out['received_at'] = received.isoformat()
                observe(response)
        return _parse(response, symbols, day, received, out)
    except fuyao.ReferenceUnavailable as exc:
        safe = {'rate_limited', 'daily_limited', 'quota cooldown'}
        return dict(out, reason=str(exc) if str(exc) in safe else 'reference_unavailable')
    except httpx.TimeoutException:
        return dict(out, reason='timeout')
    except (httpx.HTTPError, OSError, ValueError, TypeError, ArithmeticError, AttributeError):
        return dict(out, reason='transport_or_payload')
