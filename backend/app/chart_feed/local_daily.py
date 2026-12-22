"""Adjusted calendar charts from verified on-disk revisions. No vendor client is used."""
import asyncio
import csv
import os
from bisect import bisect_left, bisect_right
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import fsum, isfinite
from pathlib import Path
from sqlite3 import connect, Error as SQLiteError, Row

import json

from pydantic_core import from_json
import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number
from app.services import daily_warehouse
from app.services.data_evidence import SH, quote_time
from app.services.enrichment import limit_evidence, membership
from app.services.history_catalog import chart_cutoff, valid_bars
from app.services.limit_calculation import from_evidence
from app.services.period_chart import period_bounds
from .local_minutes import local_calendar
from .listing_dates import listing_evidence
from . import signed_daily
from .period_store import PeriodStore, _metadata, _ENVELOPE


def _unified(code, cutoff):
    path = daily_warehouse.ROOT / 'daily_unified.sqlite3'
    if not path.is_file():
        return None, {}
    with closing(connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
        rows = db.execute('SELECT payload,fetched_at FROM series WHERE code=? AND adjustment=?',
                          (code, 'f')).fetchall()
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'series_windows' in tables:
            # write_snapshot stores only inspected forward-adjusted revisions in this table.
            rows.extend(db.execute('SELECT payload,fetched_at FROM series_windows WHERE code=?', (code,)))
        checks = db.execute('SELECT detail FROM checks WHERE code=? ORDER BY checked_at DESC',
                            (code,)).fetchall() if 'checks' in tables else []
    # A verified suspension/pre-listing day has no expected candle. Preserve that
    # evidence across overlapping audit windows; a real candle takes precedence.
    audits = [from_json(row[0]) for row in checks]
    metadata = {
        'listing': next((r['listing_date'] for r in audits if r.get('listing_date')), None),
        'suspended': {d for r in audits for d in r.get('suspended', [])},
        'pre_listing': {d for r in audits if not r.get('listing_pending') for d in r.get('pre_listing', [])},
        'pending_listing': {d for r in audits if r.get('listing_pending') for d in r.get('pre_listing', [])},
    }
    versions = []
    for encoded, fetched in rows:
        bars = from_json(encoded, cache_strings=False)
        # Warehouse writer stores one validated, sorted, de-duplicated OHLCV revision per row.
        n = bisect_left(bars, cutoff, key=lambda b: b['t'])
        if n:
            bars = bars[:n] if n < len(bars) else bars
            versions.append((bars, fetched))
    metadata['earliest_revision'] = min(versions, key=lambda v: (v[0][0]['t'], -len(v[0])), default=None)
    revision = max(versions, key=_rank, default=None)
    # The daily collector refreshes only the newest sessions into `series`, while the
    # long verified history lives in `series_windows`. A fresh two-bar tail must not
    # hide 500 bars of corroborated history: join an earlier window whose overlap
    # prices match exactly (same qfq vintage), newest bars winning the overlap.
    if revision:
        joined, _ = extend_history(revision, [v for v in versions if v is not revision])
        revision = joined
        # A short ex-dividend revision can disagree with yesterday's entire
        # history. Keep that overlapping vintage for display-only validation.
        # The revision returned to review and trading consumers stays untouched.
        first, last = revision[0][0]['t'], revision[0][-1]['t']
        previous = max((v for v in versions if v[0][0]['t'] < first <= v[0][-1]['t'] < last),
                       key=_rank, default=None)
        if previous:
            metadata['previous_revision'], _ = extend_history(previous, versions)
    return revision, metadata


def _rank(version):
    bars, stamp = version
    return bars[-1]['t'], len(bars), str(stamp or '')


def _indexed_daily(code, cutoff):
    """Only certified forward-adjusted rows may enter a forward-adjusted daily chart."""
    index = daily_warehouse.ROOT/'history_index.sqlite3'
    if not index.is_file():
        return None
    try:
        with closing(connect(index.resolve().as_uri()+'?mode=ro',uri=True,timeout=.1)) as db:
            locations = db.execute("""SELECT d.path,d.size,d.mtime_ns,c.original_code
                FROM coverage c JOIN datasets d ON d.id=c.dataset_id
                WHERE c.code=? AND c.start<? ORDER BY c.end DESC""",(code,cutoff)).fetchall()
    except SQLiteError:
        return None
    best = None
    for path,size,modified,symbol in locations:
        try:
            path = Path(path)
            st = path.stat()
            if (st.st_size,st.st_mtime_ns)!=(size,modified):
                continue
            with closing(connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.1)) as db:
                db.row_factory = Row
                cols = {r[1] for r in db.execute('PRAGMA table_info(stock_daily_kline)')}
                basis = 'adjustment' if 'adjustment' in cols else 'cq' if 'cq' in cols else None
                if not basis or not {'open','high','low','close','code','trade_date'}<=cols:
                    continue
                # Generic legacy "volume"/"amount" columns have no verified units.
                volume,amount = (field if field in cols else 'NULL' for field in ('volume_lots','amount_yuan'))
                raw = db.execute(f"""SELECT trade_date t,open o,high h,low l,close c,
                    {volume} v,{amount} a FROM stock_daily_kline
                    WHERE code=? AND trade_date<? AND {basis} IN ('f','qfq','前复权') ORDER BY trade_date""",(symbol,cutoff))
                bars = valid_bars([dict(r) for r in raw],cutoff)
            if bars:
                version = bars,datetime.fromtimestamp(st.st_mtime,SH).isoformat()
                if not best or _rank(version)>_rank(best):
                    best = version
        except (OSError,SQLiteError):
            continue
    return best


def _confirmed_prefix(code, revision):
    """Dates before the current revision that dated local evidence already covers.

    The primary snapshot plus its checks prove every expected session up to the
    revision start. A CSV slice can then carry the earlier bars without the
    unverified tail of an unrelated revision.
    """
    if not revision or len(revision[0]) < 2:
        return None
    path = daily_warehouse.ROOT / 'daily_unified.sqlite3'
    if not path.is_file():
        return None
    start = revision[0][0]['t']
    try:
        with closing(connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'checks' not in tables:
                return None
            # A verified history repair records its covered sessions in the
            # detail payload; a bare row range alone proves nothing.
            covered = set()
            for (detail,) in db.execute('SELECT detail FROM checks WHERE code=?', (code,)):
                try:
                    proof = json.loads(detail or '{}')
                except ValueError:
                    continue
                if proof.get('status') != 'complete':
                    continue
                # New checks carry dated proof; legacy rows only counted presence
                # and can never certify which sessions were covered.
                present = proof.get('present_dates')
                if not isinstance(present, list):
                    continue
                covered.update(d for d in present if isinstance(d, str) and d < start)
    except (OSError, ValueError, SQLiteError):
        return None
    return (revision[0][0]['t'], frozenset(covered))


def _archive_csv(code, cutoff, primary, *, extended=False, confirmed=None):
    """Read one stock CSV revision. File edges rule out unusable revisions before parsing."""
    if len(code)!=6 or not code.isascii() or not code.isdigit():
        return None
    root = Path(os.getenv('GUANMAI_DAILY_CSV_ROOT','/srv/guanmai/market/stock/A股数据'))
    path = root / code / f'{code}_daily_qfq.csv'
    try:
        with path.open('rb') as raw:
            raw.readline()
            first = raw.readline()[:10].decode('ascii')
            size = raw.seek(0, os.SEEK_END)
            raw.seek(max(0,size-1024))
            tail = raw.read().splitlines()
            if not first or not tail or first >= cutoff:
                return None
            last = tail[-1][:10].decode('ascii')
            # The join only takes an earlier prefix of a copy that is already
            # corroborated against the snapshot. Anything else stays refused.
            corroborated = (confirmed is not None and first < confirmed[0] and last >= confirmed[0]
                            and primary is not None and confirmed[0] == primary[0][0]['t'])
            shared = corroborated and first < confirmed[0]
            if not extended and primary and not shared and last < primary[0][-1]['t']:
                return None  # a non-extending read only ever accepts a current revision
            # A revision contained in the held window adds nothing.
            if primary and not shared:
                existing = primary[0]
                if first >= existing[0]['t'] and last <= existing[-1]['t']:
                    return None
                if extended and last < existing[0]['t']:
                    return None  # stops before the snapshot starts, so no join
            raw.seek(0)
            lines = raw.read().decode('utf-8-sig').splitlines()
            revision = datetime.fromtimestamp(os.fstat(raw.fileno()).st_mtime, SH).isoformat()
    except (OSError, UnicodeError):
        return None
    reader = csv.reader(lines)
    header = next(reader, ())
    fields = ('日期','股票代码','开盘','最高','最低','收盘','成交量','成交额','涨跌额')
    if not all(k in header for k in fields):
        return None
    dt, sym, op, hi, lo, cl, vol, amt, chg = (header.index(k) for k in fields)
    result = []
    conflicts = set()
    for row in reader:
        try:
            day = row[dt]
            if day >= cutoff:
                break
            if row[sym] != code or date.fromisoformat(day).isoformat()!=day:
                continue
            o, h, l, c, v, a = map(float, (row[op],row[hi],row[lo],row[cl],row[vol],row[amt]))
            if not (all(map(isfinite,(o,h,l,c,v,a))) and l<=min(c,o)<=max(c,o)<=h and (l>0 or extended and (v>0 or a>0)) and v>=0 and a>=0):
                continue
            change = number(row[chg])
            previous = round(c-change,8) if change is not None else None
            bar = dict(t=day,o=o,h=h,l=l,c=c,pc=previous if previous and previous>0 else None,v=v,a=a,sf=None)
        except (IndexError,ValueError):
            continue
        if result and day<=result[-1]['t']:
            if day<result[-1]['t']:
                return None  # A non-chronological archive cannot certify its edge dates.
            if bar != result[-1]:
                conflicts.add(day)
            continue
        result.append(bar)
    if conflicts:
        result = [r for r in result if r['t'] not in conflicts]
    if confirmed is not None and primary:
        anchor, covered = confirmed
        matches = {b['t']: b for b in primary[0]}
        trusted = covered | {b['t'] for b in primary[0] if b['t'] >= anchor}

        def agrees(row):
            other = matches.get(row['t'])
            return other is not None and all(abs(row[k] - other[k]) < .005 for k in 'ohcl')

        # Only sessions that are verified, or that sit at/after the anchor inside
        # the snapshot, can certify the copy. A stale vintage agrees on the
        # interior but never reaches the anchor, so it fails here.
        overlap = [r for r in result if (r['t'] in covered or r['t'] >= anchor) and agrees(r)]
        if len(overlap) < 20 or not agrees(result[-1]):
            return None
        # Past the anchor the snapshot wins; unverified archive dates are dropped.
        result = [r for r in result if r['t'] < anchor or r['t'] in trusted]
    return (result,revision) if result else None


async def _evidence(code, signal_day):
    """Reduce market-wide JSON to this symbol before sending it through the DB connection."""
    symbol_keys = ['sector_of_stock:' + code, 'limit_prices:' + code, 'paper_live_limits:' + code,
                   'market_quote:' + code]
    market_keys = ['basic_stock_list', 'market_snapshot_all', 'stockpool_strong',
                   'stockpool_broken_board', 'stockpool_subnew']
    full = code + ('.SH' if code.startswith('6') else '.BJ' if code.startswith(('4','8','92')) else '.SZ')
    async with engine.connect() as db:
        result = await db.execute(text("""
            SELECT api,status,fetched_at,
                CASE WHEN api=ANY(:symbol_keys) THEN payload
                     WHEN jsonb_typeof(payload)='object' AND
                          (payload ? :code OR payload ? :full) THEN
                       jsonb_build_array(coalesce(payload->:code,payload->:full) || jsonb_build_object('code', CAST(:code AS text)))
                     ELSE jsonb_path_query_array(
                       CASE WHEN jsonb_typeof(payload)='array' THEN payload
                            ELSE coalesce(payload->'list',payload->'items',payload->'todayList','[]'::jsonb) END,
                       '$[*] ? (@.dm == $short || @.dm == $full || @.code == $short || @.code == $full || @.c == $short || @.c == $full)',
                       jsonb_build_object('short', CAST(:code AS text),'full', CAST(:full AS text))) END AS payload
            FROM wb_evidence WHERE trade_date=:day AND api=ANY(:keys) AND status IN ('ready','local')
        """), dict(day=signal_day,code=code,full=full,symbol_keys=symbol_keys,keys=symbol_keys+market_keys))
        return {r['api']:dict(r) for r in result.mappings()}


async def _archived_daily(code, cutoff):
    # The collector for kline_history:<code> explicitly sets interval=d, cq=f.
    async with engine.connect() as db:
        result = await db.execute(text("""
            SELECT payload,fetched_at,trade_date FROM wb_evidence
            WHERE api=:api AND trade_date<=:cutoff AND status IN ('ready','local')
            ORDER BY trade_date DESC LIMIT 30
        """), dict(api='kline_history:' + code, cutoff=cutoff))
        for row in result.mappings():
            bars = valid_bars(row['payload'], cutoff)
            if bars:
                for bar in bars:
                    for field in ('v', 'a', 'pc', 'sf'):
                        bar[field] = number(bar.get(field))
                return (bars, row['fetched_at']), row['trade_date']
    return None, None


def _archive_suspensions(unified, bars, archive_stamp):
    """Recover omitted suspension dates, never prices, from the same qfq vintage.

    A long CSV may omit flat, zero-turnover suspension markers that fall outside
    the date windows covered by the warehouse's checks. Both revisions have
    already been cut to the requested horizon. Reject unmatched edges and any
    disagreement on a shared OHLC, even if the latest price happens to match.
    """
    if not unified or not bars or not unified[0]:
        return set()
    # Only the retrospective 'latest' view may use today's local receipts.
    # The caller's historical chart cutoff limits bar dates, not receipt times.
    now = datetime.now(SH)
    for stamp, last in ((unified[1], unified[0][-1]['t']), (archive_stamp, bars[-1]['t'])):
        received = quote_time(stamp)
        if not received or received > now or received.date().isoformat() < last:
            return set()
    markers = {b['t'] for b in unified[0]
               if b.get('sf') == 1 and b.get('v') == b.get('a') == 0
               and (b.get('pc') or 0) > 0 and all(b[k] == b['pc'] for k in 'ohlc')}
    if not markers:
        return set()
    selected = {b['t']: b for b in bars}
    markers -= selected.keys()
    if not markers:
        return set()
    matches = []
    for source in unified[0]:
        day = source['t']
        other = selected.get(day)
        if not other:
            continue
        if any(abs(source[k] - other[k]) >= .005 for k in 'ohlc'):
            return set()
        if (source.get('v') or 0) > 0 and (other.get('v') or 0) > 0:
            matches.append(day)
    if len(matches) < 20:
        return set()
    return {d for d in markers if matches[0] < d < matches[-1]}


def _coverage(observed, calendar, cutoff, metadata):
    listing = metadata.get('listing')
    end = bisect_left(calendar, cutoff)
    base = calendar[max(0, end-250):end]
    listed = [d for d in base if d in observed or
              ((not listing or d >= listing) and d not in metadata.get('pre_listing',()))]
    suspended = metadata.get('suspended',set()) - observed
    expected = [d for d in listed if d not in suspended]
    missing = [d for d in expected if d not in observed]
    complete = len(base)==250 or bool(listing and base and base[0]<=listing<cutoff)
    return dict(expected=len(expected),present=len(expected)-len(missing),missing=missing,
                suspended=sorted(suspended.intersection(listed)),
                target=len(expected) if listing and complete else 250, listing_date=listing,
                pre_listing_excluded=len(base)-len(listed),listing_source=metadata.get('listing_source'),
                status='ready' if complete and not missing else 'partial',
                note=f'核对最近250个交易日，排除上市前日期及已核验无行情的停牌日（{len(listed)-len(expected)}天）。')


def _aggregate(bars, period, end, calendar, gaps):
    # Rows from a revision are already chronological. Determine calendar bounds once per
    # candle, rather than for each daily bar; use binary searches for session/gap slices.
    last = len(bars)-1
    begin = 0
    items = []
    while begin <= last:
        first = bars[begin]['t']
        start, finish = period_bounds(date.fromisoformat(first), period)
        lo, hi = start.isoformat(), finish.isoformat()
        after = bisect_right(bars, hi, lo=begin+1, key=lambda b:b['t'])
        chunk = [b for b in bars[begin:after] if b.get('sf')!=1 and b.get('v')!=0]
        if chunk:
            reasons = []
            if begin==0 and lo<first:
                lower, upper = bisect_left(calendar,lo), bisect_right(calendar,hi)
                if (lower<upper and calendar[lower]<first or
                        lower==upper and any((start+timedelta(days=i)).weekday()<5
                        for i in range((date.fromisoformat(first)-start).days))):
                    reasons.append('首段从可用日线起点开始')
            if hi>end:
                future = bisect_right(calendar,end)
                if (future<len(calendar) and calendar[future]<=hi or
                    (not calendar or calendar[-1]<hi) and any(
                        (date.fromisoformat(end)+timedelta(days=i)).weekday()<5
                        for i in range(1,(finish-date.fromisoformat(end)).days+1))):
                    reasons.append('截至所选日期，周期未结束')
            index = bisect_left(gaps,lo)
            if index<len(gaps) and gaps[index]<=hi:
                reasons.append('周期内有日线缺口')
            def total(k):
                values = [b.get(k) for b in chunk]
                return fsum(values) if all(v is not None and v>=0 for v in values) else None
            items.append(dict(t=chunk[-1]['t'],period_start=lo,period_end=hi,
                first_trade_date=chunk[0]['t'],sessions=len(chunk),o=chunk[0]['o'],c=chunk[-1]['c'],
                l=min(b['l'] for b in chunk),h=max(b['h'] for b in chunk),pc=chunk[0].get('pc'),
                v=total('v'),a=total('a'),source='daily',partial=bool(reasons),partial_reason='；'.join(reasons)))
        begin = after
    return items


def _render_fallback(code, day, period, view, cutoff, calendar, metadata, body, now):
    """Use only the canonical file; validate its physical symbol, price basis and actual cutoff."""
    path = PeriodStore().path(code, period, day)
    try:
        with path.open('rb') as file:
            pf = pq.ParquetFile(file)
            meta = _metadata(pf, path)
            saved = from_json(pf.schema_arrow.metadata[_ENVELOPE])
            if (meta['layout'] != 'period_bars' or saved.get('adjustment') not in ('f','前复权')
                    or saved.get('view') != view or saved.get('signal_date') != day
                    or saved.get('period', 'day') != period):
                return None
            bound = date.fromisoformat(saved['bar_cutoff_exclusive']).isoformat()
            if bound > cutoff or (view=='signal' and bound != cutoff):
                return None
            stamp = datetime.fromisoformat(meta['fetched_at'])
            if stamp.tzinfo is None:
                return None
            rows = []
            from app.datahub.parquet_query import daily_range
            physical = daily_range(code,'0001-01-01',bound,opened=file,layout='period')
            for entry in physical:
                symbol,key=entry['code'],entry['bar_time']
                b = from_json(entry['row_json'], cache_strings=False)
                t = date.fromisoformat(b['t']).isoformat()
                if (symbol != code or key != t or t >= bound or (rows and t <= rows[-1]['t'])
                        or not all(isinstance(b.get(k),(int,float)) and isfinite(b[k]) for k in ('o','c','l','h'))
                        or not 0 < b['l'] <= min(b['o'],b['c']) <= max(b['o'],b['c']) <= b['h']):
                    return None
                rows.append(b)
        if not rows or len(rows)!=meta['bar_count'] or meta.get('through_day')!=rows[-1]['t']:
            return None
        if period=='day':
            coverage = _coverage({b['t'] for b in rows},calendar,cutoff,metadata)
            gaps = coverage['missing']
            result = {**body,'coverage':coverage,'start':rows[0]['t']}
        else:
            known_missing = set(meta.get('missing_days',[])) | set(saved.get('gaps',{}).get('missing_days',[]))
            first = rows[0].get('first_trade_date') or rows[0]['period_start']
            available = set(calendar[bisect_left(calendar,first):bisect_left(calendar,cutoff)])
            available -= metadata.get('suspended',set()) | metadata.get('pre_listing',set())
            covered = set()
            previous_period = ''
            for b in rows:
                lo, hi = (d.isoformat() for d in period_bounds(date.fromisoformat(b['t']),period))
                start = b.get('first_trade_date') or lo
                if (lo!=b['period_start'] or hi!=b['period_end'] or lo<=previous_period
                        or not lo<=start<=b['t']<=hi):
                    return None
                previous_period = lo
                session_slice = calendar[bisect_left(calendar,start):bisect_right(calendar,b['t'])]
                actual = (set(session_slice) & available) - known_missing
                # An aggregate with fewer contributing days and no exact labels
                # cannot tell which sessions are absent. Never invent those dates.
                if b.get('source') != 'native' and (b.get('source')!='daily' or len(actual)!=b.get('sessions')):
                    return None
                covered.update(actual)
            gaps = sorted((available-covered) | {d for d in known_missing if first<=d<cutoff})
            result = {**body,'start':first,'partial_periods':[dict(t=b['t'],reason=b.get('partial_reason',''))
                     for b in rows if b.get('partial')]}
        age = (now-stamp).total_seconds()
        result.update(items=rows,count=len(rows),end=rows[-1]['t'],source_kind='period_cache',
                      fetched_at=meta['fetched_at'],status='partial' if gaps else 'ready' if calendar else 'calendar_unknown',
                      cache={'refreshed_at':meta['fetched_at'],
                             'stale':day==now.date().isoformat() and age>(60 if period=='day' else 15)},
                      gaps={'missing_days':gaps,'missing_times':[],'count':len(gaps)})
        if period=='day':
            result.update(available_series=1,note='前复权周期快照，行业和涨跌停参考对应所选信号日。')
        return result
    except (OSError, pa.ArrowInvalid, ValueError, TypeError, KeyError, IndexError):
        return None


def extend_history(current, archives):
    """Join only a strictly earlier prefix with a corroborated OHLC overlap."""
    oldest = None
    if current is None:
        return None, None
    for archive in sorted((x for x in archives if x), key=lambda x: x[0][0]['t'], reverse=True):
        newer, stamp = current
        older = archive[0]
        if older[0]['t'] >= newer[0]['t']:
            continue
        if oldest is None or (older[0]['t'], -len(older)) < (oldest[0][0]['t'], -len(oldest[0])):
            oldest = archive
        cut = bisect_left(older, newer[0]['t'], key=lambda b: b['t'])
        matches = {b['t']: b for b in older[cut:]}
        overlap = [(b, matches[b['t']]) for b in newer if b['t'] in matches]
        prices_match = all(abs(a[k]-b[k]) < .005 for a,b in overlap for k in ('o','h','l','c'))
        if len(newer) < 20:
            # A fresh short tail (the daily collector only refreshes the newest
            # sessions) joins when every tail date inside the older span is
            # corroborated by an exact price match; dates beyond it extend.
            covered = sum(1 for b in newer if b['t'] <= older[-1]['t'])
            joined = bool(overlap) and len(overlap) == covered and prices_match
        else:
            joined = len(overlap) >= 20 and prices_match
        if joined:
            current = (older[:cut] + newer, stamp)
    if oldest and oldest[0][0]['t'] >= current[0][0]['t']:
        oldest = None
    return current, oldest


def _cash_event(code, start, end, now):
    """Local, unique CNY cash-only action. Never infer a factor from a price gap."""
    from app.services import fuyao_daily as ref
    try:
        manifest = ref.status()
        if not manifest.get('day') or manifest['day'] < end:
            return None
        index = manifest['datasets'][ref.EVENTS]
        received = index['received_at']
        if datetime.fromisoformat(received) > now:
            return None
        symbol = ref.full_code(code)
        if any(c['thscode'] == symbol and start < c['day'] <= end for c in index['conflicts']):
            return None
        events = ref._slice(ref._root()/index['index'], symbol, 'ex_date_ms',
                            ref._ms(start) + 1, ref._ms(end))
        if len(events) != 1:
            return None
        event = events[0]
        amount = number(event['dividend_per_share'])
        if (event['currency'] != 'CNY' or event['per_share_bonus'] != 0
                or event['allotment_ratio'] != 0 or amount is None or amount <= 0):
            return None
        return dict(day=ref._date(event['ex_date_ms']), amount=amount, received_at=received)
    except (OSError, KeyError, TypeError, ValueError, pa.ArrowException, ref.ReferenceUnavailable):
        return None


def _cash_bridge(code, previous, current, calendar, now):
    """Verify two qfq vintages against an independent cash action and the ex-date pc."""
    old, fresh = previous[0], current[0]
    anchor = old[-1]['t']
    event = _cash_event(code, anchor, fresh[-1]['t'], now)
    if not event:
        return None
    i = bisect_left(calendar, event['day'])
    if not i or i >= len(calendar) or calendar[i] != event['day'] or calendar[i-1] != anchor:
        return None
    overlap = [bar for bar in fresh if bar['t'] <= anchor]
    past = {bar['t']: bar for bar in old if bar['t'] >= fresh[0]['t']}
    ex = next((bar for bar in fresh if bar['t'] == event['day']), None)
    if (not overlap or overlap[-1]['t'] != anchor or len(past) != len(overlap)
            or not ex or ex.get('pc') is None or abs(ex['pc'] - overlap[-1]['c']) >= .005):
        return None
    cash = Decimal(str(event['amount']))

    def shift(value):
        return float((Decimal(str(value))-cash).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))

    # Validate *every* shared OHLC before transforming the chart copy. Refuse
    # unsupported events, stale/mixed bases or ambiguous rounding.
    for bar in overlap:
        match = past.get(bar['t'])
        if not match or any(abs(shift(match[k]) - bar[k]) >= .005 for k in 'ohlc'):
            return None
    prefix = [{**b, **{k: shift(b[k]) for k in ('o','h','l','c','pc') if b.get(k) is not None}}
              for b in old if b['t'] < fresh[0]['t']]
    return (prefix + fresh, current[1]), {**event, 'overlap':len(overlap), 'usage':'chart_only',
                                         'source':'fuyao', 'previous_at':previous[1], 'current_at':current[1]}


def _listed_chart_bars(code, bars, view, listing, source, recorded):
    """Some BJ feeds prepend flat, zero-turnover prices before the IPO.

    Remove only a corroborated placeholder prefix from the display copy.
    Any trade, unknown field, or disagreement keeps the evidence visible.
    """
    if (view != 'latest' or not code.startswith('92') or not listing or not bars
            or source not in ('basic_ipo_calendar', 'local_exchange_stock_master')
            or (recorded and recorded != listing) or bars[0]['t'] >= listing):
        return bars
    first = next((i for i, b in enumerate(bars) if b['t'] >= listing), None)
    if first is None or bars[first]['t'] != listing:
        return bars
    opening = bars[first]
    if (opening.get('v') or 0) <= 0 or (opening.get('a') or 0) <= 0:
        return bars
    price = bars[0].get('c')
    if price is None or any(
        b.get('v') != 0 or b.get('a') != 0 or any(b.get(k) != price for k in 'ohlc')
        for b in bars[:first]
    ):
        return bars
    return bars[first:]


async def local_daily(code, day, period, view, now, *, full=False):
    cutoff = chart_cutoff(day, view, today=now)
    end = (date.fromisoformat(cutoff)-timedelta(days=1)).isoformat()
    tasks = [asyncio.to_thread(_unified, code, cutoff), local_calendar()]
    if period=='day':
        tasks.append(_evidence(code, day))
    tasks.extend((asyncio.to_thread(signed_daily.read,code,cutoff),asyncio.to_thread(listing_evidence,code)))
    data = await asyncio.gather(*tasks)
    (revision, metadata), calendar = data[:2]
    unified = revision
    if view == 'latest' and metadata.get('pending_listing'):
        # A later pair of IPO receipts can explain a retrospective data gap.
        # Keep it out of signal/asof views that cannot attest to that receipt.
        metadata = {**metadata, 'pre_listing': metadata['pre_listing'] | metadata['pending_listing']}
    through = bisect_left(calendar,cutoff)
    target = calendar[through-1] if through else end
    evidence_date = None
    # Local history order: unified adjusted series, indexed verified archives,
    # other already-local verified revisions. Network backfill belongs to the
    # history repair worker, never to a day/week/month/year chart request.
    available = int(bool(revision))
    indexed_source = False
    if not revision or revision[0][-1]['t'] < target:
        indexed = await asyncio.to_thread(_indexed_daily,code,cutoff)
        available += int(bool(indexed))
        if indexed and (not revision or _rank(indexed)>_rank(revision)):
            revision,indexed_source = indexed,True
    if not revision or revision[0][-1]['t'] < target:
        archive, vintage = await _archived_daily(code,cutoff)
        available += int(bool(archive))
        if archive and (not revision or _rank(archive)>_rank(revision)):
            revision, evidence_date, indexed_source = archive, vintage, False
    archive_source = False
    confirmed = await asyncio.to_thread(_confirmed_prefix, code, revision)
    disk = await asyncio.to_thread(_archive_csv, code, cutoff, revision, extended=True, confirmed=confirmed)
    if disk:
        available += 1
    if disk and (revision is None or _rank(disk) > _rank(revision)):
        earlier = revision
        revision, evidence_date, archive_source = disk, None, True
    else:
        earlier = disk
    previous_start = revision[0][0]['t'] if revision else None
    revision, other = extend_history(revision, [metadata.get('earliest_revision'), earlier])
    if revision and revision[0][0]['t'] != previous_start:
        archive_source = True
    chart_packet=data[-2]
    cash_bridge = None
    previous = metadata.get('previous_revision')
    if view == 'latest' and revision and previous and revision[0][0]['t'] == unified[0][0]['t']:
        if chart_packet:
            previous, _ = extend_history(previous, [chart_packet[0]])
        bridge = await asyncio.to_thread(_cash_bridge, code, previous, revision, calendar, now)
        if bridge:
            revision, cash_bridge = bridge
            archive_source = True
            if other and other[0][0]['t'] >= revision[0][0]['t']:
                other = None
    choices = {}
    if other:
        choices = dict(start=other[0][0]['t'], end=other[0][-1]['t'], count=len(other[0]))
        if full:
            revision, evidence_date, archive_source = other, None, True
    chart_metadata=None
    if chart_packet:
        signed_revision,packet_metadata=chart_packet
        available+=1
        if (not revision or _rank(signed_revision)>=_rank(revision) or
                full and signed_revision[0][0]['t']<revision[0][0]['t']):
            revision,chart_metadata=signed_revision,packet_metadata
            archive_source,indexed_source=False,False
            choices={}
            metadata={**metadata,'suspended':set(packet_metadata['suspended'])}
        elif signed_revision[0][0]['t']<revision[0][0]['t']:
            if view == 'latest':
                revision, _ = extend_history(revision, [signed_revision])
            if signed_revision[0][0]['t']<revision[0][0]['t']:
                choices=dict(start=signed_revision[0][0]['t'],end=signed_revision[0][-1]['t'],count=len(signed_revision[0]))
            else:
                archive_source = True
                choices = {}
    bars, fetched = revision if revision else ([],None)
    # Archived CSVs can carry weekend filler rows (e.g. 000001 1991); the trading
    # calendar is authoritative, so drop anything it does not list before locking
    # observed/coverage/signed-price flags to the bars that actually render.
    if bars and calendar:
        sessions = set(calendar)
        bars = [b for b in bars if b['t'] in sessions]
    if view == 'latest' and disk and revision is disk:
        omitted = _archive_suspensions(unified, bars, fetched)
        if omitted:
            metadata = {**metadata, 'suspended': metadata.get('suspended', set()) | omitted}
    listing,listing_source=data[-1]
    bars = _listed_chart_bars(code, bars, view, listing, listing_source, metadata.get('listing'))
    observed = {b['t'] for b in bars}
    if listing and (not bars or listing<=bars[0]['t']):
        recorded=metadata.get('listing')
        if not recorded or recorded==listing:
            metadata={**metadata,'listing':listing,'listing_source':listing_source}
    coverage = _coverage(observed,calendar,cutoff,metadata)
    base = dict(view=view,signal_date=day,bar_cutoff_exclusive=cutoff,adjustment='前复权',
                history_archive=choices or None, archive_selected=bool(full and other),
                signed_adjusted_prices=any(b['l']<=0 for b in bars),
                fetched_at=fetched,end=bars[-1]['t'] if bars else None)
    if period=='day':
        ev = data[2]
        limits = limit_evidence(ev,code,day)
        limits['calculated'] = from_evidence(ev,code,day,limits.get('upper'))
        gaps = coverage['missing']
        body = dict(**base, items=bars, count=len(bars), start=bars[0]['t'] if bars else None,
                    coverage=coverage, membership=membership(ev,code), limits=limits,
                    source_kind='managed_history' if archive_source else 'indexed_history' if indexed_source else 'provider_cache', available_series=available, evidence_date=evidence_date,
                    note=('本地历史档案前复权。' if archive_source or indexed_source else '本地量脉前复权。') + '价格取同一版本，行业和涨跌停参考对应所选信号日。')
    else:
        first = bars[0]['t'] if bars else target
        exempt = metadata.get('suspended',set()) | metadata.get('pre_listing',set())
        missing = set(calendar[bisect_left(calendar,first):through]) - observed - exempt
        invalid = {b['t'] for b in bars if b.get('sf')!=1 and b.get('v')==0} - exempt
        # A two-day revision cannot certify an entire week/month/year simply
        # because its first available row is already near the end of the period.
        gaps = sorted(missing | invalid | set(coverage['missing']))
        items = _aggregate(bars,period,end,calendar,gaps)
        body = dict(**base, period=period,items=items,count=len(items),start=items[0]['first_trade_date'] if items else None,
                    source_kind='daily_aggregate',local_only=True,native_verified=0,native_mismatches=0,
                    partial_periods=[dict(t=b['t'],reason=b['partial_reason']) for b in items if b['partial']])
        body['end'] = items[-1]['t'] if items else None
    if cash_bridge and not chart_metadata and not (full and other):
        body['cash_adjustment'] = cash_bridge
        if period == 'day':
            body['note'] = '前复权图表，现金分红已按本地除息记录与重叠日行情核对。'
    if chart_metadata:
        body['chart_revision']={k:chart_metadata[k] for k in ('source','source_api','received_at','through','adjustment','usage','source_packets')}
        if period=='day':
            body['source_kind']='chart_qfq_packet'
            body['note']='量脉同一份前复权行情，早期可含零或负值，专供历史图表。'
    body['gaps'] = dict(missing_days=gaps, missing_times=[], count=len(gaps))
    if fetched:
        body['cache'] = {'refreshed_at': fetched if isinstance(fetched,str) else fetched.isoformat()}
    body['status'] = 'partial' if gaps else 'missing' if not body['items'] else 'ready' if through else 'calendar_unknown'
    if not revision:
        snapshot = await asyncio.to_thread(_render_fallback,code,day,period,view,cutoff,calendar,metadata,body,now)
        if snapshot:
            return snapshot
    return body
