"""Archive *non-strict* local concept clues, separately from dated membership.

--day YYYY-MM-DD, --recent N or --all. Both PostgreSQL sessions are read-only.
Rank tags and sector leaders are observations, not constituent lists. Old lists
keep their own vintage. Neither group is eligible for execution or strict PIT.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
import json
from pathlib import Path
import sys
import unicodedata

import psycopg2

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE / 'backend')]
from app.chart_feed.panel_windows import row_time
from app.chart_feed.period_store import _replacement
from app.liangmai.parsing import records
from app.services import concept_receipts
from app.services.data_evidence import SH, quote_time
from app.services.market_panels import monitor_code
from scripts.build_ths_taxonomy import DEFAULT_DSN
from scripts.v9_baseline import connect

ROOT = concept_receipts.root()
POOLS = ('stockpool_limit_up', 'stockpool_broken_board', 'stockpool_strong')
POPULAR, LEADER, YOUZI = 'anomaly_popularity_rank', 'sector_concept_list', 'youzi_sector_fund_concept'
LM, THS = 'lm_sector_member', 'ths_board_member_local'
VALID = """status='ready' AND fetched_at<=%(cutoff)s
           AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date::text=trade_date"""


def readonly(db):
    db.set_session(readonly=True, autocommit=True)
    with db.cursor() as cur:
        cur.execute('SHOW transaction_read_only')
        if cur.fetchone() != ('on',):
            raise RuntimeError('read_only_required')
        cur.execute("SET statement_timeout='15s'")
        cur.execute("SET lock_timeout='500ms'")


def pool_days(cur, params, day=None, recent=None):
    cur.execute(f"""SELECT trade_date FROM wb_evidence_history WHERE {VALID}
        AND api=ANY(%(pools)s) AND (%(day)s IS NULL OR trade_date=%(day)s)
        GROUP BY trade_date HAVING count(DISTINCT api)=3
        ORDER BY trade_date DESC LIMIT %(recent)s""",
        dict(params, day=day, recent=recent))
    days = [d for d, in cur]
    # Filter on the receipt date before selecting the newest immutable receipt.
    cur.execute(f"""SELECT DISTINCT ON (trade_date,api) trade_date,api,payload
        FROM wb_evidence_history WHERE {VALID} AND trade_date=ANY(%(days)s)
        AND api=ANY(%(pools)s) ORDER BY trade_date,api,fetched_at DESC,id DESC""",
        dict(params, days=days))
    pools = defaultdict(dict)
    for d, api, payload in cur:
        pools[d][api] = records(payload)
    result = {}
    for d in days:
        if not all(pools[d].get(api) for api in POOLS):
            continue  # Never replace yesterday's successful build with a partial input.
        stocks = {}
        for api in POOLS:
            for r in pools[d][api]:
                code = monitor_code(r.get('dm'))
                if code and r.get('date', d) == d:
                    stocks.setdefault(code, norm(r.get('mc')))
        if stocks:
            result[d] = stocks
    return result


def norm(name):
    return ''.join(unicodedata.normalize('NFKC', str(name or '')).split())


def receipts(cur, day, params):
    # Resolve a name-only Youzi leader against the last complete security master
    # already received on that day. Never borrow a later or present-day master.
    cur.execute(f"""SELECT api,id,fetched_at,payload FROM wb_evidence_history
        WHERE {VALID} AND trade_date=%(day)s AND api=ANY(%(sources)s)
        ORDER BY fetched_at,id""", dict(params, day=day, sources=[POPULAR, LEADER, YOUZI]))
    for source, rid, stamp, payload in cur.fetchall():
        names = defaultdict(set)
        if source == YOUZI:
            cur.execute(f"""SELECT payload FROM wb_evidence_history
                WHERE {VALID} AND trade_date=%(day)s AND api='basic_stock_list'
                AND (fetched_at,id) <= (%(cutoff)s,%(rid)s)
                ORDER BY fetched_at DESC,id DESC LIMIT 1""", dict(day=day, cutoff=stamp, rid=rid))
            master = cur.fetchone()
            for row in records(master[0] if master else None):
                if (code := monitor_code(row.get('dm'))) and (name := norm(row.get('mc'))):
                    names[name].add(code)
        yield source, rid, stamp, payload, names


def clues(source, payload, names, day, received):
    rows = payload.get('rows') if source == YOUZI and isinstance(payload, dict) else payload
    for r in records(rows):
        if r.get('date', day) != day or r.get('trade_date', day) != day:
            continue
        if source == POPULAR:
            tag = r.get('tag')
            tags = tag.get('concept_tag') if isinstance(tag, dict) else None
            if isinstance(tags, list):
                for label in tags:
                    yield monitor_code(r.get('code')), norm(r.get('name')), label
        elif source == LEADER:
            stamp = row_time(r)
            if stamp and stamp.date().isoformat() == day and stamp <= received:
                yield monitor_code(r.get('lzgdm')), norm(r.get('lzgmc')), r.get('mc')
        elif source == YOUZI:
            stamp = quote_time(r.get('update_time'))
            name = norm(r.get('leader'))
            codes = names.get(name, ())
            if (len(codes) == 1 and r.get('date') == day and stamp
                    and stamp.date().isoformat() == day and stamp <= received):
                yield next(iter(codes)), name, r.get('name')


def legacy(cur, codes):
    cur.execute("""SELECT left(m.stock_code,6),m.sector_code,t.name,m.updated_at,t.updated_at,'lm_sector_member'
        FROM lm_sector_member m JOIN lm_sector_tree t ON t.code=m.sector_code
        WHERE m.sector_code ~ '^chgn_[0-9]+$' AND left(m.stock_code,6)=ANY(%s)
        UNION ALL
        SELECT left(stock_code,6),board_code,board_name,updated_at,updated_at,'ths_board_member_local'
        FROM ths_board_member_local WHERE index_type='概念指数'
          AND board_code ~ '^88[56][0-9]{3}([.]TI)?$' AND left(stock_code,6)=ANY(%s)
        ORDER BY 1,2""", (codes, codes))
    prior = defaultdict(list)
    for code, key, name, member_at, catalog_at, source in cur:
        at, known = quote_time(member_at), quote_time(catalog_at)
        if at and known and name and name.strip():
            prior[code].append((max(at, known), dict(
                key=key, name=name.strip().removeprefix('A股-热门概念-'), source=source, at=at.isoformat())))
    return prior


def build(day, stocks, observations, legacy_rows, cutoff):
    hints = defaultdict(list)
    seen = set()
    for source, rid, stamp, payload, names in observations:
        at = quote_time(stamp)
        if not at or at.date().isoformat() != day or at > cutoff:
            continue
        for code, name, label in clues(source, payload, names, day, at):
            if not name or stocks.get(code) != name or not isinstance(label, str) or not label.strip():
                continue
            key = (code, source, label.strip())
            if key not in seen:  # retain the first matching receipt per stock, concept and source
                seen.add(key)
                hints[code].append(dict(name=label.strip(), source=source, at=at.isoformat(), id=rid))
    prior = {}
    for code in stocks:
        rows = [item for known, item in legacy_rows.get(code, ())
                if known.date().isoformat() < day and known <= cutoff]
        if rows:
            prior[code] = rows
    return dict(day=day, hints=dict(hints), prior=prior)


def publish(root, data):
    day = date.fromisoformat(data['day']).isoformat()
    path = root / f'{day}.local.json'
    if not (data['hints'] or data['prior']):
        return 'empty'
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    if path.exists():
        old = path.read_bytes()
        if old == encoded:
            return 'unchanged'
        previous = json.loads(old)
        for group in ('prior', 'hints'):
            if previous.get(group) and not data[group]:
                return 'kept_previous'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _replacement(path) as tmp:
        tmp.write(encoded)
    return 'published'


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--day', type=date.fromisoformat)
    mode.add_argument('--recent', type=int)
    mode.add_argument('--all', action='store_true')
    args = ap.parse_args()
    if args.recent is not None and args.recent < 1:
        ap.error('--recent requires a positive number of sessions')
    params = dict(cutoff=datetime.now(SH), pools=list(POOLS))
    counts = Counter()
    with closing(connect()) as db, db.cursor() as cur:
        readonly(db)
        sessions = pool_days(cur, params, args.day.isoformat() if args.day else None, args.recent)
        if not sessions:
            print('no complete stock pools; archives untouched')
            return 1
        with closing(psycopg2.connect(DEFAULT_DSN, connect_timeout=4)) as old, old.cursor() as ref:
            readonly(old)
            prior = legacy(ref, sorted(set().union(*sessions.values())))
        for day, stocks in sessions.items():
            data = build(day, stocks, receipts(cur, day, params), prior, params['cutoff'])
            status = publish(ROOT, data)
            counts[status] += 1
            print(f"{day} pool={len(stocks)} hints={len(data['hints'])} prior={len(data['prior'])} {status}")
    print(json.dumps(dict(days=len(sessions), **counts)))
    return int(bool(counts['empty'] or counts['kept_previous']))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except psycopg2.Error as exc:
        sys.exit(f'concept archive failed: {type(exc).__name__}')
