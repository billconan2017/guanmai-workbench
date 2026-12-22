"""Point-in-time opening chart audit. No collectors, publication, trading or HTTP.

Use the same observations across arms. Re-rank *versions* after exclusion:
removing a published Youzi winner alone would hide a valid Sina alternative.
A five-minute close is not a one-minute sample. 09:30 is reported separately.
"""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import json
from math import ceil, isfinite
import re
import sqlite3

from app.chart_feed import market_minutes as mm
from app.chart_feed.store import ParquetStore
from app.chart_feed.validation import eligible_times, validate_session
from app.datahub.parquet_query import _verified_chart
from app.services import merge_sources as merge
from app.services.data_evidence import SH, quote_time

_ARMS = {
    'normal': merge.SOURCE_PRIORITY,
    'no_youzi': tuple(x for x in merge.SOURCE_PRIORITY if x != 'youzi'),
    'strict': ('liangmai',),
}


def _fetch(cur, sql, params):
    cur.execute(sql, params)
    keys = [d[0] for d in cur.description]
    return [dict(zip(keys, row)) for row in cur.fetchall()]


def _observations(cur, day, now, codes, diagnostics):
    args = dict(day=day, at=now, codes=codes)
    snapshots, quotes, calibrated, backups = (defaultdict(list) for _ in range(4))
    # Look up source identity through the immutable receipt, never infer it
    # merely from a stock name or an 'ok' row in a multi-origin table.
    for r in _fetch(cur, """
        WITH receipts AS (
          SELECT r.observed_at FROM wb_feed_receipt r JOIN wb_evidence_history e ON e.id=r.evidence_id
          WHERE r.trade_date=%(day)s AND r.observed_at<=%(at)s
            AND e.trade_date=%(day)s AND e.api='market_snapshot_all' AND e.status='ready'
        )
        SELECT m.code,m.trade_date,m.minute,m.price,m.open,m.high,m.low,m.prev_close,
               m.volume,m.amount,m.source_at,m.observed_at,m.batch_id,m.quality,
               EXISTS(SELECT 1 FROM receipts r WHERE r.observed_at=m.observed_at)
                AND m.batch_id=to_char(m.observed_at AT TIME ZONE 'Asia/Shanghai','HH24MISS') AS proven
        FROM wb_market_minute m WHERE m.trade_date=%(day)s AND m.code=ANY(%(codes)s)
          AND m.quality IN ('ok','backfill') AND m.observed_at<=%(at)s AND m.source_at<=%(at)s
          AND m.price>0 ORDER BY m.code,m.minute
    """, args):
        if r['quality'] == 'ok':
            snapshots[r['code']].append(r)
            if not r['proven']:
                diagnostics['unlinked_snapshot'] += 1
        elif r['batch_id'] in mm.BACKFILL_SOURCES:
            backups[r['code']].append(r)
        elif not (r['batch_id'] or '').startswith('native@'):
            diagnostics['unlinked_backfill'] += 1
        # native@ is just an incomplete copy of the calibration table below.
    for r in _fetch(cur, """
        SELECT code,trade_date,quote_at,observed_at,price,prev_close,source
        FROM wb_quote_observations WHERE trade_date=%(day)s AND code=ANY(%(codes)s)
          AND source IN ('market_quote_multi','market_quote') AND quote_at<=%(at)s
          AND observed_at<=%(at)s AND observed_at BETWEEN quote_at AND quote_at+interval '20 seconds'
          AND price>0 AND prev_close>0 ORDER BY code,quote_at
    """, args):
        quotes[r['code']].append(r)
    for r in _fetch(cur, """
        SELECT DISTINCT ON(code,minute) code,minute AS t,minute AS source_at,observed_at,
               open AS o,high AS h,low AS l,price AS c,volume_lots AS v,amount,
               source_api AS source, quality
        FROM wb_market_minute_calibration
        WHERE trade_date=%(day)s AND code=ANY(%(codes)s) AND observed_at<=%(at)s AND minute<=%(at)s
        ORDER BY code,minute,observed_at DESC
    """, args):
        calibrated[r['code']].append(r)
    return snapshots, quotes, calibrated, backups


def _versions(day, now, codes, diagnostics):
    path = merge._path(None)
    result = defaultdict(dict)
    if not path.is_file():
        diagnostics['no_version_store'] += 1
        return result
    symbols = []
    for code in codes:
        try:
            symbols.append(merge.stock_symbol(code))
        except ValueError:
            diagnostics['unknown_market'] += 1
    if not symbols:
        return result
    try:
        # One local read transaction, not the mixed materialized publication.
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.2)) as db:
            db.execute('PRAGMA query_only=ON')
            rows = db.execute("""SELECT symbol,ts,src,fetched_at,payload FROM minute_versions
                WHERE day=? AND fetched_at<=? AND symbol IN (""" + ','.join('?' for _ in symbols) +
                ") ORDER BY symbol,ts,src,fetched_at", [day,now.isoformat(timespec='microseconds'),*symbols])
            for symbol, stamp, src, seen, payload in rows:
                try:
                    item = json.loads(payload)
                    source = item['source']
                    valid = source in mm.NATIVE_MINUTES if src=='liangmai' else (
                        source == mm.BACKFILL_SOURCES.get(src+'1m') and src in ('sina','youzi'))
                    if (not valid or item['symbol']!=symbol or item['code']!=symbol[:6] or item['src']!=src
                            or item['ts']!=stamp or stamp[:10]!=day or item['adjust']!='n'
                            or quote_time(seen)>now):
                        raise ValueError
                    bar, _ = merge.merge_sources([{**item,'fetched_at':seen}])
                    result[symbol[:6]][stamp[11:16],src] = bar
                except (TypeError,ValueError,KeyError):
                    diagnostics['invalid_version'] += 1
    except sqlite3.Error:
        diagnostics['unreadable_versions'] += 1
        return defaultdict(dict)
    return result


def _native(root, code, day, now, diagnostics):
    path = root._path(code,day,'1m')
    if not path.is_file():
        return {}
    raw, observed, grade = _verified_chart(path)
    if grade!='receipt' or not observed or quote_time(observed)>now:
        diagnostics['unavailable_or_late_partition'] += 1
        return {}
    batch = validate_session(code,day,'1m',raw,now=now)
    accepted = {}
    for row in batch.rows:
        if row['source'] in mm.NATIVE_MINUTES and quote_time(row['time']) <= quote_time(observed):
            accepted[row['time'][11:16]] = dict(row, src='liangmai', source_at=row['time'],
                                                  observed_at=observed, price_kind=mm.CALIBRATED)
        else:
            diagnostics['unknown_partition_source'] += 1
    return accepted


def _project(code, now, expected, observations, versions, native, arm):
    """Respect the chart order: measured candles, sampled prices, then public holes."""
    allowed = _ARMS[arm]
    snaps, quotes, calibrated, backups = observations
    rows = {}
    for r in snaps:
        if not r['proven'] and arm=='strict':
            continue
        if r['code']!=code or r['trade_date']!=now.date():
            continue
        row = mm._chart_row(r,mm.SAMPLE,now)
        if row is not None and row['time'][11:16] in expected:
            rows[row['time'][11:16]] = row
    mm._add_live(rows,code,now,expected,quotes,calibrated)
    for src in allowed:
        for (hm,origin), bar in versions.items():
            if origin!=src or hm not in expected:
                continue
            old = rows.get(hm)
            if not mm.prefer_published_minute(old,bar,now):
                continue
            rows[hm] = mm._merged_row(bar)
    for raw in backups:
        if raw['code']!=code or raw['trade_date']!=now.date() or raw['batch_id'] not in mm.BACKFILL_SOURCES:
            continue
        bar = mm._backfill_row(raw,now)
        if bar and bar['src'] in allowed and bar['time'][11:16] in expected:
            rows.setdefault(bar['time'][11:16],bar)
    mm.sample_counter_volumes(rows)
    rows.update(native)
    return rows


def _pair(row):
    v,a = row.get('volume_lots'),row.get('amount_yuan')
    return (v is not None and a is not None and isfinite(v) and isfinite(a)
            and min(v,a)>=0 and (v==0)==(a==0))


def _summarize(frames, slots, now):
    sources = Counter()
    kinds = Counter()
    latest = {}
    ages, candle_ages = [], []
    current_quotes = 0
    candles = []
    full = qty = estimated = empty = missing = opening = 0
    for code, rows in frames.items():
        opening += int('09:30' in rows)
        received = [rows[hm] for hm in slots if hm in rows]
        missing += len(slots)-len(received)
        empty += not received
        full += bool(slots) and len(received)==len(slots)
        # Chart prices include floor-labelled quotes. Count those separately
        # from completed OHLC minutes and disclose still-forming point labels.
        labels = [r['time'][11:16] for r in received if r.get('price_kind')!='sampled_quote']
        if labels:
            finished = quote_time(rows[max(labels)]['time'])
            candles.append(finished)
            candle_ages.append(int((now-finished).total_seconds()))
        for row in received:
            kind = {mm.CALIBRATED:'native','sampled_quote':'sampled','public_minute':'public'}[row['price_kind']]
            if kind=='sampled' and row['time'][11:16]==now.strftime('%H:%M'):
                current_quotes += 1
            kinds[kind] += 1
            sources[row['source']] += 1
            if _pair(row):
                if kind=='sampled':
                    estimated += 1
                else:
                    qty += 1
        if received:
            at = max(quote_time(r['source_at']) for r in received)
            latest[code] = at
            ages.append(int((now-at).total_seconds()))
    return dict(points=sum(kinds.values()),native=kinds['native'],sampled=kinds['sampled'],
                public=kinds['public'],qty_amount=qty,estimated_qty_amount=estimated,missing=missing,
                sources=dict(sources),full_codes=full,empty_codes=empty,opening_0930=opening,
                latest_at=max(latest.values()).isoformat() if latest else None,
                age_p95_s=sorted(ages)[ceil(.95*len(ages))-1] if ages else None,
                age_max_s=max(ages, default=None),forming_floor_quotes=current_quotes,
                full_ohlc_codes=sum(all(hm in rows and rows[hm]['price_kind']!='sampled_quote'
                                        for hm in slots) for rows in frames.values()),
                latest_ohlc_at=max(candles).isoformat() if candles else None,
                ohlc_age_p95_s=sorted(candle_ages)[ceil(.95*len(candle_ages))-1] if candle_ages else None)


def _diff(normal, other, slots):
    affected = lost = changed = substitutions = pair_lost = 0
    examples = []
    for code, original in normal.items():
        base = other[code]
        holes = [hm for hm in slots if hm in original and hm not in base]
        replaced = [hm for hm in slots if hm in original and hm in base
                    and original[hm]['source']!=base[hm]['source']]
        qty = [hm for hm in slots if hm in original and _pair(original[hm]) and not _pair(base.get(hm,{}))]
        price = [hm for hm in slots if hm in original and hm in base and original[hm]['close']!=base[hm]['close']]
        lost += len(holes)
        substitutions += len(replaced)
        pair_lost += len(qty)
        changed += len(price)
        if holes or replaced or price or qty:
            affected += 1
            examples.append(dict(code=code,missing=holes,replaced=replaced[:5],price_changed=price[:5],
                                 qty_lost=qty[:5]))
    examples.sort(key=lambda r: -len(r['missing']))
    return dict(affected_codes=affected,lost_points=lost,changed_close=changed,
                substitutions=substitutions,lost_qty_amount=pair_lost,examples=examples[:4])


def sample(cur,day:str,now,codes:list[str])->dict:
    """Compare the same receipt cutoff; pass the opening day in Shanghai time."""
    if now.tzinfo is None or now.astimezone(SH).date()!=date.fromisoformat(day):
        raise ValueError('expected same-day timestamp with timezone')
    now = now.astimezone(SH)
    codes = list(dict.fromkeys(str(c) for c in codes if re.fullmatch(r'[0-9]{6}',str(c))))
    eligible = eligible_times(day,'1m',now)
    slots = [hm for hm in eligible if hm!='09:30']
    meta = dict(scope=len(codes),expected_per_code=len(slots),expected=len(codes)*len(slots),
                as_of=now.isoformat(),through=slots[-1] if slots else None)
    if not slots or not codes:
        return dict(meta,status='no_codes' if not codes else 'before_first_close')
    diag = Counter()
    observed = _observations(cur,day,now,codes,diag)
    versions = _versions(day,now,codes,diag)
    public = defaultdict(set)
    for code in codes:
        for (hm,origin) in versions[code]:
            if hm in slots and origin in ('sina','youzi'):
                public[origin].add((code,hm))
        for raw in observed[3][code]:
            bar = mm._backfill_row(raw,now)
            if bar and bar['time'][11:16] in slots:
                public[bar['src']].add((code,bar['time'][11:16]))
    meta['youzi_available_points'] = len(public['youzi'])
    meta['sina_available_points'] = len(public['sina'])
    store = ParquetStore()
    frames = {arm:{} for arm in _ARMS}
    for code in codes:
        inputs = tuple(group[code] for group in observed)
        native = _native(store,code,day,now,diag)
        for arm in _ARMS:
            frames[arm][code] = _project(code,now,set(eligible),inputs,versions[code],native,arm)
    sums = {k:_summarize(rows, slots, now) for k,rows in frames.items()}
    a = _diff(frames['normal'],frames['no_youzi'],slots)
    b = _diff(frames['normal'],frames['strict'],slots)
    return dict(meta,status='partial' if sums['strict']['missing'] or diag['unreadable_versions'] else 'ok',
                diagnostics=dict(diag),**sums,delta_no_youzi=a,delta_strict=b,
                examples=(a['examples'] or b['examples'])[:3])
