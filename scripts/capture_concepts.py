"""Archive current concepts for the full dated three-pool union, never backdate.

Run before the session for yesterday's names, and after the close for today's
actual pool. Vendor timestamps here are receipt times, not effective dates.
No write to wb_evidence, candidate ranking or account. Restart from valid rows.
"""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime
import fcntl
import json
from pathlib import Path
import re
import sys

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1]/'backend')]
from app.adapters import fuyao
from app.liangmai.client import liangmai
from app.liangmai.parsing import records, source_date
from app.services import concept_receipts as archive
from app.services.data_evidence import SH
from app.services.sector_evolution import POOLS, _stocks
from scripts.youzi_ab import eligibility, local_db, publish


def pool(cur, day):
    cur.execute("""SELECT DISTINCT ON (api) api,payload FROM wb_evidence_history
         WHERE trade_date=%s AND status='ready' AND api=ANY(%s)
           AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date::text=trade_date
           AND fetched_at<=CURRENT_TIMESTAMP
         ORDER BY api,fetched_at DESC,id DESC""", (day, list(POOLS)))
    sources = {api: [row for row in records(payload)
                     if all(source_date(row[k]) == day for k in ('date','trade_date','tradeDate') if row.get(k))]
               for api, payload in cur.fetchall()}
    return sorted(_stocks(sources)), sorted(set(POOLS)-sources.keys())


def lm_boards(data):
    boards = {}
    for row in records(data):
        key = str(row.get('code') or row.get('Code') or '')
        name = str(row.get('name') or '').removeprefix('A股-热门概念-').strip()
        if re.fullmatch(r'chgn_[0-9]+', key) and name:
            if boards.setdefault(key, name) != name:
                return {}
    return boards


def window(at):
    if '07:00' <= at.strftime('%H:%M') < '09:05':
        return 'pre'
    if '15:10' <= at.strftime('%H:%M') < '23:55':
        return 'close'


async def capture(day, pool_day, codes, vendor, phase):
    path = archive.root()/f'{day}.{phase}.{vendor}.json'
    stocks = archive.direct(path, day, vendor)
    if path.exists() and not stocks and not archive.read(path, day):
        raise RuntimeError('unreadable previous capture')
    pending = sorted(set(codes)-stocks.keys())
    initial, failed, calls = len(stocks), 0, 0
    step = fuyao.MAX_BATCH if vendor == 'ths' else 1

    def save():
        publish(path, dict(day=day, source=vendor, phase=phase, pool_day=pool_day,
                           stocks=stocks, missing=sorted(set(codes)-stocks.keys())))
    for i in range(0, len(pending), step):
        if i and vendor == 'lm':
            # Shared gateway limits also apply. No more than 30 lookups per minute.
            await asyncio.sleep(2)
        at = datetime.now(SH)
        if at.date().isoformat() != day or window(at) != phase:
            break
        batch = pending[i:i+step]
        try:
            if vendor == 'ths':
                result = await asyncio.to_thread(fuyao.lookup, batch, kind='cn_concept')
                calls += result['calls']
                rows = result['stocks']
            else:
                code = batch[0]
                result = await liangmai.call('sector_of_stock', {'ts_code':code}, timeout=8)
                calls += 1
                if str(result.get('code')) in ('429', 'http_429', 'rate_limited'):
                    break
                boards = lm_boards(result.get('data')) if result.get('ok') else {}
                rows = {code:dict(at=datetime.now(SH).isoformat(), boards=boards)} if boards else {}
        except (fuyao.ReferenceUnavailable, TimeoutError, ValueError) as exc:
            print(vendor, type(exc).__name__, flush=True)
            rows = {}
        if datetime.now(SH).date().isoformat() != day:
            break
        if rows:
            stocks.update(rows)
            failed = 0
            if step > 1 or len(stocks) % 10 == 0:
                save()
        else:
            failed += 1
            if failed >= (1 if step > 1 else 4):
                break
    save()
    print(json.dumps(dict(day=day,pool_day=pool_day,phase=phase,source=vendor,requested=len(codes),
                          lookups=calls,new=len(stocks)-initial,matched=len(set(codes)&stocks.keys()),
                          missing=len(set(codes)-stocks.keys()))), flush=True)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    now = datetime.now(SH)
    day, phase = now.date().isoformat(), window(now)
    with closing(local_db()) as db, db.cursor() as cur:
        state, calendar = eligibility(cur, day, now)
        if state != 'open' or not phase:
            print(day, state, 'outside_capture_window')
            return
        target = day if phase == 'close' else max(d for d in calendar if d < day)
        codes, gaps = pool(cur, target)
    print(day, phase, 'pool', target, len(codes), 'missing_sources', gaps, flush=True)
    if not codes:
        raise SystemExit('empty dated stock pool')
    if args.check:
        return
    archive.root().mkdir(mode=0o700, parents=True, exist_ok=True)
    with (archive.root()/'capture.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await capture(day, target, codes, 'ths', phase)
        await liangmai.connect()
        try:
            await capture(day, target, codes, 'lm', phase)
        finally:
            await liangmai.close()


if __name__ == '__main__':
    asyncio.run(main())
