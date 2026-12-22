"""Publish one verified forward-adjusted price vintage, retaining the previous revision."""
import json
from datetime import date, timedelta
from math import isclose

from app.liangmai.parsing import records, source_date, number
from app.services import daily_warehouse as daily


def checked_rows(payload, code, end, *, allow_chart_signed=False):
    raw = records(payload)
    for row in raw:
        exchange = 'SZ' if code.startswith(('00', '30')) else 'SH' if code.startswith(('60', '68')) else 'BJ'
        if any(str(row[k]).upper() not in (code, f'{code}.{exchange}') for k in ('code', 'dm', 'full_code', 'ts_code') if row.get(k)):
            raise ValueError('unexpected symbol')
        if (row.get('cq') or row.get('adjustment') or 'f') not in ('f', 'qfq', '前复权'):
            raise ValueError('unexpected price adjustment')
    if allow_chart_signed and any(number(r.get('l')) is not None and number(r['l']) <= 0 and number(r.get('sf')) != 1 for r in raw):
        from app.chart_feed.signed_daily import check_signed
        return check_signed(raw, code, end)
    result = daily.inspect(raw, (), '1900-01-01', end)
    if result['invalid_dates']:
        invalid=set(result['invalid_dates'])
        signed=[r for r in raw if source_date(r.get('t')) in invalid
                and number(r.get('l')) is not None and number(r.get('l'))<0]
        if signed:
            raise ValueError('signed_qfq_prices: '+str(len(signed))+' historical bars; positive-price primary preserved')
    if result['invalid_dates'] or result['conflict_dates']:
        raise ValueError('invalid or conflicting daily prices')
    # Include explicit zero OHLC suspension records even though they are not chart bars.
    suspensions = {source_date(r.get('t')) for r in raw if str(r.get('sf')) in ('1', '1.0')
                   and all(r.get(k) is not None and float(r[k]) == 0 for k in ('o', 'h', 'l', 'c'))}
    return {r['t']: r for r in result['items']}, suspensions


def join_chunks(previous, incoming):
    """Adjacent windows must overlap on actual OHLC before sharing a qfq vintage."""
    if previous and incoming:
        overlap = previous.keys() & incoming.keys()
        if not overlap or any(not isclose(previous[d][k], incoming[d][k], rel_tol=0, abs_tol=1e-7)
                              for d in overlap for k in ('o', 'h', 'l', 'c')):
            raise ValueError('unverified qfq overlap between chunks')
    return previous | incoming


def bounds(db, code, end):
    stored = daily.snapshot_rows(db, code)
    dates = {r['t'] for row in stored for r in json.loads(row['payload'])}
    if dates and max(dates) > end:
        raise ValueError('a newer revision exists')
    return min(dates) if dates else None, dates


def request_start(primary_first, expected, fallback):
    """Cover both the stored vintage and every requested trading date."""
    if not primary_first:
        return min(expected | {fallback})
    return min(expected | {primary_first})


def retry_truncated_request(primary_first, expected, reason):
    return bool(primary_first and expected and primary_first > min(expected)
                and reason.startswith('uncovered dates: '))


def publish(db, code, expected, bars, suspended, received_at, start, end, source, *, outside_roster=()):
    if not bars:
        raise ValueError('empty upstream daily series')
    with db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT * FROM series WHERE code=?', (code,)).fetchone()
        if old and old['adjustment'] != 'f':
            raise ValueError('primary is absent or has a different adjustment')
        _, historic = bounds(db, code, end)
        missing_old = sorted(historic - bars.keys())
        missing_new = sorted(expected - bars.keys() - suspended)
        if missing_old or missing_new:
            raise ValueError('uncovered dates: '+','.join(sorted(set(missing_old+missing_new))[:12]))
        payload = json.dumps([bars[d] for d in sorted(bars)], ensure_ascii=False, allow_nan=False)
        if not old or payload != old['payload']:
            db.execute("""INSERT INTO series_windows(code,fetched_at,endpoint,payload)
                SELECT code,fetched_at,endpoint,payload FROM series WHERE code=? AND NOT EXISTS
                (SELECT 1 FROM series_windows w WHERE w.code=series.code AND w.payload=series.payload
                 AND w.endpoint IS series.endpoint AND w.fetched_at IS series.fetched_at)""", (code,))
            db.execute('INSERT INTO series VALUES(?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET payload=excluded.payload,endpoint=excluded.endpoint,fetched_at=excluded.fetched_at',
                       (code, 'f', received_at, source, payload))
        detail = dict(expected=len(expected), present=len(expected & bars.keys()),
                      suspended=sorted(expected & suspended), outside_dated_roster=sorted(outside_roster),
                      missing=[], storage='single_qfq_revision')
        db.execute('INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?)',
                   (start, end, code, 'complete', json.dumps(detail), received_at))
    return len(bars)


def chunks(start, end):
    # Provider caps can vary. Small overlapping windows keep both boundary and vintage auditable.
    lo, stop = date.fromisoformat(start), date.fromisoformat(end)
    while lo <= stop:
        hi = min(stop, lo+timedelta(days=365))
        yield lo.isoformat(), hi.isoformat()
        if hi == stop:
            break
        lo = hi-timedelta(days=28)
