"""Verify the last three exchange sessions from local evidence; never write a trading table.

Run with the service's PG_* environment. --output saves full per-minute/per-bucket
evidence. --publish publishes only its compact summary for System Inspection.
"""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

import psycopg2
from pydantic_core import from_json
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.chart_feed.local_daily import local_daily, _archive_csv, _indexed_daily
from app.config import get_settings
from app.database import engine
from app.liangmai.parsing import number, records, snapshot_records
from app.services.data_evidence import quote_time
from app.services.data_evidence import source_after
from app.services.data_quality_gate import (CHECKS, MINUTE, SH, candidate_buckets, check_drill,
                                            buildGateRows, gate_path, instant, minute_checks, slots)
from app.services.daily_warehouse import ROOT as DAILY_ROOT
from app.services.market_minute_archive import archive_path, calibrated_path
from app.services.market_session import session_state, stored_calendar
from app.services.workbench import code_of


def atomic_json(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False, encoding='utf-8') as stream:
        try:
            json.dump(body, stream, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)


def scalar(cur, sql, args):
    cur.execute(sql, args)
    row = cur.fetchone()
    return row[0] if row else None


def universe_and_candidates(cur, day, previous, cutoff):
    master = scalar(cur, """SELECT payload FROM wb_evidence_history WHERE api='basic_stock_list'
        AND trade_date=%s AND status IN ('ready','local') AND fetched_at <= %s
        ORDER BY fetched_at DESC,id DESC LIMIT 1""", (str(day), cutoff))
    symbols = {code_of(r) for r in records(master)} - {None}
    cur.execute("""SELECT code,min(created_at) FROM wb_paper_signals WHERE trade_date=%s AND created_at<=%s
            GROUP BY code ORDER BY min(created_at),code""", (str(day), cutoff))
    current = dict(cur.fetchall())
    prior = scalar(cur, """SELECT payload FROM wb_paper_batches WHERE trade_date=%s AND phase='review'
          AND (created_at AT TIME ZONE 'Asia/Shanghai')::date = %s AND created_at<=%s
          ORDER BY created_at DESC LIMIT 1""", (str(previous), previous, cutoff))
    planned = [r.get('code') for r in (prior or {}).get('rows', [])]
    pool = list(dict.fromkeys(c for c in [*current, *planned] if isinstance(c, str) and len(c) == 6 and c.isdigit()))[:60]
    return symbols, pool


def receipts(conn, day, cutoff, symbols, pool):
    cached_stamp = lru_cache(24000)(quote_time)
    counts, seen = defaultdict(set), defaultdict(list)
    targets = set(pool)
    packets = 0
    with conn.cursor(name='source_receipts') as cur:
        cur.itersize = 1
        cur.execute("""SELECT fetched_at,payload::text FROM wb_evidence_history WHERE trade_date=%s
            AND api='market_snapshot_all' AND status IN ('ready','local') AND fetched_at<=%s ORDER BY fetched_at,id""",
                    (str(day), cutoff))
        for receipt, encoded in cur:
            arrival = receipt.astimezone(SH)
            packets += 1
            for row in snapshot_records(from_json(encoded, cache_strings=False)):
                code = row['code']
                if code not in symbols and code not in targets:
                    continue
                stamp = cached_stamp(row.get('t'))
                if not stamp or stamp.date() != day or source_after(stamp,arrival) or (arrival - stamp).total_seconds() > 120:
                    continue
                if (number(row.get('p')) or 0) <= 0 or number(row.get('pc')) is None or (number(row.get('v')) or 0) <= 0:
                    continue
                minute = stamp.replace(second=0, microsecond=0)
                if code in symbols:
                    counts[minute].add(code)
                if code in targets:
                    seen[code].append((stamp, arrival, 'market_snapshot_all'))
    return counts, seen, packets


def normalized(cur, day, cutoff, universe, pool, audit_at):
    archive = archive_path(day)
    columns = ['code', 'minute', 'source_at', 'observed_at', 'quality']
    evidence, primary, arrivals = defaultdict(list), defaultdict(set), defaultdict(set)
    fills = defaultdict(lambda: [0, 0])
    def consume(data):
        for code, minute, stamp, receipt, quality in data:
            if quality in ('repeat', 'backfill') and minute < cutoff:
                fills[minute][int(quality == 'backfill')] += 1
            if quality != 'ok' or not stamp or not receipt or (source_after(stamp,receipt) or receipt>cutoff) or stamp.replace(second=0,microsecond=0) != minute:
                continue
            if code in universe:
                primary[minute].add(code)
                arrivals[receipt.astimezone(SH).replace(second=0, microsecond=0)].add(code)
            if code in pool:
                evidence[code].append((stamp.astimezone(SH), receipt.astimezone(SH), 'market_snapshot_all'))
    if archive.is_file():
        for batch in pq.ParquetFile(archive).iter_batches(columns=columns):
            consume(zip(*(batch.column(i).to_pylist() for i in range(len(columns)))))
    else:
        cur.execute("""SELECT code,minute,source_at,observed_at,quality FROM v_minute_ok
                   WHERE trade_date=%s AND quality='ok' AND observed_at<=%s""", (day, cutoff))
        while batch := cur.fetchmany(5000):
            consume(batch)
    native = calibrated_path(day)
    if native.is_file():
        columns = ['code', 'minute', 'observed_at', 'source_api']
        table = pq.read_table(native, columns=columns, filters=[('code', 'in', list(pool)), ('quality', '=', 'calibrated')]) if pool else None
        rows = zip(*(table.column(i).to_pylist() for i in range(4))) if pool else []
    else:
        cur.execute("""SELECT code,minute,observed_at,source_api FROM wb_market_minute_calibration
                WHERE trade_date=%s AND code=ANY(%s) AND quality='calibrated' AND observed_at<=%s""",
                    (day, list(pool), audit_at))
        rows = cur.fetchall()
    for code, stamp, receipt, api in rows:
        if stamp <= receipt <= audit_at:
            evidence[code].append((stamp.astimezone(SH), receipt.astimezone(SH), api))
    if not archive.is_file():
        cur.execute("""SELECT minute, count(*) FILTER (WHERE quality='repeat'), count(*) FILTER (WHERE quality='backfill')
                       FROM wb_market_minute WHERE trade_date=%s AND minute<%s AND quality IN ('repeat','backfill')
                       GROUP BY minute""", (day, cutoff))
        fills = {m: (r,b) for m,r,b in cur}
    return primary, evidence, arrivals, fills


def observed_receipts(cur, day, cutoff, universe):
    # Header-only successes, failed probes, stale-cache returns and cooldown skips
    # provide no observation rows. A verified repeated receipt carries real rows.
    cur.execute("SELECT to_regclass('wb_feed_observation')")
    if not cur.fetchone()[0] or not universe:
        return {}
    cur.execute("""SELECT date_trunc('minute', r.observed_at),count(DISTINCT o.code),
               count(*) FILTER (WHERE o.quality='repeat'),count(*) FILTER (WHERE o.quality='ok')
        FROM wb_feed_receipt r JOIN wb_feed_observation o USING (evidence_id)
        WHERE r.trade_date=%s AND r.observed_at<=%s AND r.quality IN ('ok','repeat')
          AND o.quality IN ('ok','repeat') AND o.code=ANY(%s) AND o.source_at<=r.observed_at
        GROUP BY 1""", (day, cutoff, sorted(universe)))
    return {m.astimezone(SH):(n,repeats,new) for m,n,repeats,new in cur}


def daily_presence(targets):
    """Actual dated rows or confirmed exemptions, not max(t) per security."""
    found = defaultdict(set)
    path = DAILY_ROOT / 'daily_unified.sqlite3'
    if not path.is_file():
        return found
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
        for table in ('series', 'series_windows'):
            if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            q = "SELECT code,payload FROM series WHERE adjustment='f'" if table == 'series' else 'SELECT code,payload FROM series_windows'
            for code, encoded in db.execute(q):
                for bar in from_json(encoded, cache_strings=False):
                    day = bar['t']
                    if day not in targets:
                        continue
                    o, h, l, c = (number(bar.get(k)) for k in ('o', 'h', 'l', 'c'))
                    if None not in (o,h,l,c) and 0 < l <= min(o,c) <= max(o,c) <= h:
                        found[day].add(code)
        for code, payload in db.execute('SELECT code,detail FROM checks'):
            row = from_json(payload)
            for day in targets & set(row.get('suspended', []) + row.get('pre_listing', [])):
                found[day].add(code)
    return found


def extra_daily_sources(cur, targets, symbols, found):
    # Skip old indexed datasets by real coverage end, then reuse the chart's revision checks.
    index = DAILY_ROOT / 'history_index.sqlite3'
    if index.is_file():
        with sqlite3.connect(index.resolve().as_uri()+'?mode=ro', uri=True) as db:
            in_range = [r[0] for r in db.execute('SELECT DISTINCT code FROM coverage WHERE end>=?', (min(targets),))]
        cutoff = str(date.fromisoformat(max(targets)) + timedelta(days=1))
        for code in in_range:
            version = _indexed_daily(code, cutoff)
            if version:
                for row in version[0]:
                    if row['t'] in targets:
                        found[row['t']].add(code)

    cur.execute("""SELECT api,payload FROM wb_evidence WHERE api LIKE 'kline_history:______'
                 AND trade_date BETWEEN %s AND %s AND status IN ('ready','local')""", (min(targets),max(targets)))
    from app.services.history_catalog import valid_bars
    cutoff = str(date.fromisoformat(max(targets)) + timedelta(days=1))
    while batch := cur.fetchmany(50):
        for key, body in batch:
            code = key.split(':')[-1]
            for bar in valid_bars(body, cutoff):
                if bar['t'] in targets:
                    found[bar['t']].add(code)

    csv_root = Path(os.environ.get('GUANMAI_DAILY_CSV_ROOT','/srv/guanmai/market/stock/A股数据'))
    def csv_dates(code):
        path = csv_root / code / (code+'_daily_qfq.csv')
        try:
            with path.open('rb') as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(size-2048,0))
                tail = f.read().splitlines()
                if not tail or tail[-1][:10].decode('ascii') < min(targets):
                    return code, []
        except (OSError, UnicodeError):
            return code, []
        version = _archive_csv(code, cutoff, None)
        return code, [r['t'] for r in version[0] if r['t'] in targets] if version else []
    if csv_root.is_dir():
        with ThreadPoolExecutor(max_workers=4) as executor:
            for code, dates in executor.map(csv_dates, sorted(symbols)):
                for day in dates:
                    found[day].add(code)


async def day_views(pool, target):
    views = {}
    for code in pool:
        body = await local_daily(code, str(target), 'day', 'latest', instant(target,15,1))
        gaps = (body or {}).get('gaps') or {}
        last = (body or {}).get('end')
        view_dates = {b.get('t') for b in (body or {}).get('items', [])}
        suspended = set(((body or {}).get('coverage') or {}).get('suspended', []))
        present = str(target) in view_dates or str(target) in suspended
        missing = gaps.get('missing_days')
        views[code] = dict(end=last, missing_days=missing, status=(body or {}).get('status'),
                           target_present=present, ok=present and missing == [])
    return views


def measure_day(conn, day, prev, now, drill_dir, found, views, universe, pool):
    cutoff = min(now, instant(day, 15))
    grid = [m for m in slots(day) if m + MINUTE <= cutoff]
    sealed = cutoff >= instant(day, 15)
    with conn.cursor() as cur:
        primary, candidate, arrivals, fills = normalized(cur, day, cutoff, universe, set(pool), now)
        observations = observed_receipts(cur, day, cutoff, universe)
    counted, archival, packet_n = receipts(conn, day, cutoff, universe, pool)
    details = {}
    for code in pool:
        samples = candidate[code] + archival[code]
        details[code] = candidate_buckets(day, cutoff, samples, audit_at=now)
    rows = []
    for minute in grid:
        observed, repeated, new = observations.get(minute,(0,0,0))
        rows.append(dict(minute=minute.strftime('%H:%M'),stored=len(primary[minute]),fresh=len(primary[minute]),raw_packet_codes=len(counted[minute]),
                         canonical_observed=len(arrivals[minute]),receipt_observed=observed,
                         carried=fills.get(minute,(0,0))[0],backfill=fills.get(minute,(0,0))[1],repeat_rows=repeated,receipt_new_rows=new))
    a, c = minute_checks(rows, len(universe), sealed, packet_n)
    b_pass = sum(v['complete_by_cutoff'] >= 46 for v in details.values())
    drill = drill_dir / f'{day}.json'
    d = check_drill(day, json.loads(drill.read_bytes()) if drill.is_file() else None)
    target = day if sealed else prev
    checked = len(views)
    ok_views = sum(r['ok'] for r in views.values())
    missing_daily = sorted(universe - found[str(target)])
    new_count=sum(r['stored']>0 for r in rows)
    a2=dict(new_minutes=new_count,denominator=240,**{'pass':sealed and new_count>=120})
    checks = {
        'a2':a2,
        'a': a,
        'b': {'pass': sealed and bool(pool) and b_pass == len(pool), 'passing_codes': b_pass,
              'denominator': len(pool), 'min_complete': min((v['complete_by_cutoff'] for v in details.values()), default=None),
              'max_complete': max((v['complete_by_cutoff'] for v in details.values()), default=None),
              'buckets_per_day': 48, 'cutoff': cutoff.isoformat(),
              'complete_at_bucket_end': sum(v['complete'] for v in details.values()),
              'complete_by_cutoff': sum(v['complete_by_cutoff'] for v in details.values()),
              'complete_after_cutoff_same_day': sum(v['complete_after_cutoff_same_day'] for v in details.values()),
              'complete_only_later_day': sum(v['complete_only_later_day'] for v in details.values()),
              'preview_3m': {k: sum(v['preview_3m'][k] for v in details.values())
                        for k in ('elapsed_windows', 'with_any','with_all_three')}, 'late_only_complete': sum(v['late_only_complete'] for v in details.values())},
        'c': c,
        'd': d,
        'e': {'pass': bool(universe) and not missing_daily and checked > 0 and ok_views == checked,
              'target': str(target), 'daily_verified': len(universe) - len(missing_daily), 'denominator': len(universe),
              'verified_views': ok_views, 'candidate_views_tested': checked, 'scope': '全市场已核验前复权日线 / 候选池本地日线视图'}
    }
    if day<date(2026,12,10):
        for key in ('a','a2','b','c'):checks[key].update({'pass':None,'status':'N/A','reason':'分钟表于12月10日启用'})
    summary = {'day': str(day), 'as_of': cutoff.isoformat(), 'closed': sealed, 'elapsed_minutes': len(grid),
               'pass': day>=date(2026,12,11) and sealed and a2['pass'] and all(checks[k]['pass'] for k in CHECKS), 'checks': checks}
    return summary, {'minutes': rows, 'candidate_buckets': details, 'daily_unverified_codes': missing_daily, 'day_views': views}


async def audit(args):
    now = datetime.now(SH)
    anchor = date.fromisoformat(args.day) if args.day else now.date()
    if anchor > now.date():
        raise ValueError('Future audit date')
    known = await stored_calendar()
    if session_state(str(anchor), known)['state'] == 'unknown':
        raise ValueError('Exchange calendar does not cover the anchor date')
    cal = sorted({date.fromisoformat(d) for d in known if d <= str(anchor) and date.fromisoformat(d).weekday()<5})
    if len(cal) < 4:
        raise ValueError('Incomplete exchange calendar')
    settings = get_settings()
    found = daily_presence({str(d) for d in cal[-4:]})
    report = {'gate_start':'2026-12-11','earliest_unlock':'2026-12-15','anchor': str(anchor), 'as_of': now.isoformat(), 'days': [], 'details': {},
              'method': 'a 收件分钟内已落地的逐股行，重复分列；b 本交易日截止已收到的完整桶，另列桶结束时已收与跨日补足；c 仅统计全市场仓中 quality=ok 的真实源分钟，原包数量单列；d 真实上游恢复；e 统一日仓、已索引历史库、归档日线、前复权CSV及候选视图。'}
    with psycopg2.connect(host=settings.pg_host, port=settings.pg_port, user=settings.pg_user, password=settings.pg_password,
                          dbname=settings.pg_database, options='-c default_transaction_read_only=on') as conn:
        pools = {}
        with conn.cursor() as cur:
            for previous, day in zip(cal[-4:], cal[-3:]):
                pools[day] = universe_and_candidates(cur, day, previous, min(now, instant(day,15)))
            extra_daily_sources(cur, {str(d) for d in cal[-4:]}, set.union(*(v[0] for v in pools.values())), found)
        for previous, day in zip(cal[-4:], cal[-3:]):
            cutoff = min(now, instant(day, 15))
            universe, pool = pools[day]
            views = await day_views(pool, day if cutoff >= instant(day,15) else previous)
            summary, evidence = measure_day(conn, day, previous, now, args.drill_dir, found, views, universe, pool)
            report['days'].append(summary)
            report['details'][str(day)] = evidence
    report['passing_days'] = sum(r['pass'] for r in report['days'])
    report['three_days_pass'] = len(report['days']) == report['passing_days'] == 3
    report['rows'] = buildGateRows(report['days'])
    atomic_json(args.output, report)
    if args.publish:
        atomic_json(gate_path(anchor), {k:v for k,v in report.items() if k != 'details'})
    for result in report['days']:
        a,b,c,d,e = (result['checks'][k] for k in CHECKS)
        print(result['day'], 'minutes', result['elapsed_minutes'], 'a',a['with_rows'], '/240',
              'b',b['passing_codes'],'/',b['denominator'], 'c', c['minutes_5000'], '/240', 'd', d['reason'],
              'e',e['daily_verified'],'/',e['denominator'],'views', e['verified_views'],'/',e['candidate_views_tested'])
    print('passing_days', report['passing_days'], '/ 3')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', help='Anchor trading date (defaults to Shanghai today)')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--drill-dir', type=Path, required=True)
    parser.add_argument('--publish', action='store_true')
    async def main():
        try:
            await audit(parser.parse_args())
        finally:
            await engine.dispose()
    asyncio.run(main())
