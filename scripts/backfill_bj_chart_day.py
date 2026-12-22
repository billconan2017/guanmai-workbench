"""Fill only today's missing native Beijing 5m chart bars, never 1m or SQL.

Use after backfill_today_charts has recorded its scope. A run fixes its cutoff
at launch. Repeat after close for 48 bars. Resume always verifies real files.
"""
import argparse
import asyncio
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'backend'), str(ROOT)]
if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.environ.get('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))
    state = Path(os.environ.get('GUANMAI_STATE', Path.home()/'.local/share/guanmai/postgres'))
    os.environ.setdefault('PG_HOST', str(state/'socket'))
    os.environ.setdefault('PG_PORT', '55440')
    os.environ.setdefault('PG_DATABASE', 'postgres')

from scripts import backfill_today_charts as today
from scripts.restore_minute_archive import NATIVE, atomic, normalize
from app.liangmai.parsing import records, source_date
from app.market_hours import time_grid

API = 'market_bj_kline'
GRID = time_grid(5)


def target(day, through, clock, calendar):
    today.goal(day, through or '15:00', clock, calendar)
    if through and through not in GRID:
        raise ValueError('须指定5分钟结束时刻')
    slots = [s for s in GRID if s <= min(through or '15:00', today.stamp(clock))]
    if not slots:
        raise ValueError('尚无已结束的5分钟线')
    return slots


async def scope(folder, day, selected):
    saved = json.loads((folder/'scope.json').read_bytes())
    codes, skipped = saved.get('codes'), saved.get('skipped')
    listed_day, roster = await today.dated_directory(day)
    if (saved.get('day') != day or str(listed_day) != day or not roster
            or not isinstance(codes, list) or not set(codes) <= roster
            or len(codes) != len(set(codes)) or not skipped
            or skipped != [c for c in codes if today.cal.full_symbol(c).endswith('.BJ')]
            or any(not re.fullmatch(r'(?:43|83|87|88|92)[0-9]{4}', c) for c in skipped)
            or set(selected) - set(skipped)):
        raise ValueError('当日北证范围与名册不匹配')
    return list(dict.fromkeys(selected or skipped))


def params(code, day, gaps):
    # One request for the range containing holes. Lunch has no candles.
    first = datetime.fromisoformat(day+'T'+gaps[0]) - timedelta(minutes=5)
    last = datetime.fromisoformat(day+'T'+gaps[-1])
    return dict(full_code=code+'.BJ', interval='5', cq='n',
                st=first.strftime('%Y%m%d%H%M%S'), et=last.strftime('%Y%m%d%H%M%S'),
                lt=GRID.index(gaps[-1])-GRID.index(gaps[0])+1)


def decode(data, code, day, gaps, at):
    # Some replies carry identity only in the single-symbol request. Reject
    # any conflicting metadata on the response envelope or individual bars.
    def matches(item):
        return (all(str(item[k]) in (code, code+'.BJ')
                    for k in ('code','full_code','ts_code','dm','symbol') if k in item)
                and all(source_date(item[k]) == day
                        for k in ('date','trade_date','tradeDate') if k in item)
                and all(item[k] == 'n' for k in ('cq','adjust','adjustment') if k in item)
                and str(item.get('interval', 5)) == '5')

    rows = [] if isinstance(data, dict) and not matches(data) else records(data)
    batch = normalize([r for r in rows if matches(r)], code, day, 5, gaps[0], gaps[-1], API, at)
    batch.rows = [r for r in batch.rows if r['time'][11:16] in gaps]
    return batch


def missing(store, code, day, slots):
    now = today.now()
    if now.date().isoformat() != day:
        raise RuntimeError('跨日，停止补齐')
    rows = store.read_frequency(code, day, '5m')
    valid = today.validate_session(code, day, '5m', rows, now=now)
    have = {r['time'][11:16] for r in valid.rows if r['source'] in NATIVE}
    return [t for t in slots if t not in have]


async def one(store, code, day, slots, pace):
    gaps = missing(store, code, day, slots)
    result = dict(code=code, day=day, through=slots[-1], added=0,
                  result='local', missing=gaps, requests=0)
    if not gaps:
        return result
    await pace.wait()
    gaps = missing(store, code, day, slots)
    if not gaps:
        return dict(result, missing=[])
    wire = params(code, day, gaps)
    if wire['et'] > today.now().strftime('%Y%m%d%H%M%S'):
        raise RuntimeError('请求终点位于未来')
    lane = today.history_lane.set('historical')
    try:
        async with asyncio.timeout(13):
            reply = await today.liangmai.chart_request(API, wire, timeout=10, on_attempt=None)
    except TimeoutError:
        reply = dict(ok=False, code='timeout')
    finally:
        today.history_lane.reset(lane)
    at = today.now()
    if at.date().isoformat() != day:
        raise RuntimeError('跨日，停止发布')
    meta = reply.get('_meta') or {}
    result.update(request=wire, received_at=at.isoformat(), requests=meta.get('remoteCalls'), missing=gaps)
    if not reply.get('ok'):
        status = str(reply.get('code'))
        if status in ('401','403','token_missing','not_connected','invalid_request'):
            raise RuntimeError('北证5分钟接口或认证不可用')
        if status in ('429','60036'):
            pace.pause(max(15, float(meta.get('retryAfterSeconds') or 0)))
        return dict(result, result=status if status in ('429','60036','timeout','500','502') else 'gateway_error')
    batch = decode(reply.get('data'), code, day, gaps, at)
    if batch.rows:
        if today.now().date() != at.date() or batch.frequency != '5m':
            raise RuntimeError('拒绝跨日或周期不符的批次')
        # The writer also counts rows whose derived VWAP changed. Count only
        # previously missing timestamps, verified from the resulting partition.
        result['rows_changed'] = store.upsert(batch, missing_only=True)
        left = missing(store, code, day, slots)
        result['added'] = len(set(gaps) - set(left))
        result['missing'] = left
    return dict(result, result='received' if batch.rows else 'no_valid_bars',
                received=len(batch.rows))


async def run(store, day, slots, codes, pace, output):
    output.mkdir(parents=True, exist_ok=True)
    path = output/'checkpoint.json'
    # Resume interrupted runs at the next instrument, then verify the rest.
    if path.exists():
        prior = json.loads(path.read_bytes())
        if prior.get('state') == 'running' and prior.get('last') in codes:
            start = codes.index(prior['last']) + 1
            codes = codes[start:] + codes[:start]
    report = dict(day=day, api=API, through=slots[-1], expected=len(slots), total=len(codes),
                  checked=0, added=0, complete=0, confirmed_remote_calls=0, unknown_calls=0,
                  missing={}, state='running')
    with (output/'receipts.jsonl').open('a', encoding='utf-8') as ledger:
        for code in codes:
            item = await one(store, code, day, slots, pace)
            item['checked_at'] = today.now().isoformat()
            ledger.write(json.dumps(item)+'\n')
            ledger.flush()
            report.update(last=code, at=item['checked_at'])
            report['checked'] += 1
            report['added'] += item['added']
            report['confirmed_remote_calls'] += item['requests'] or 0
            report['unknown_calls'] += int(item['requests'] is None)
            if item['missing']:
                report['missing'][code] = item['missing']
            else:
                report['complete'] += 1
            if report['checked'] == len(codes):
                report['state'] = 'partial' if report['missing'] else 'complete'
            atomic(path, report)
            if report['checked'] in (1,len(codes)) or report['checked'] % 20 == 0:
                print(json.dumps({k:v for k,v in report.items() if k!='missing'}), flush=True)
    return report


async def cli(args):
    try:
        calendar = await today.stored_calendar()
        slots = target(args.day, args.through, today.now(), calendar)
        store = today.ParquetStore()
        folder = store.root/'_today_repair'/args.day
        codes = await scope(folder, args.day, [c for group in args.codes for c in group.split(',')])
        base = folder/'bj5m'
        base.mkdir(exist_ok=True)
        with (base/'job.lock').open('a') as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            await today.liangmai.connect()
            pace = today.Pace(args.rpm, shared=folder.parent/'bj5m-rate.lock')
            await run(store, args.day, slots, codes, pace, base/'probe' if args.codes else base)
    finally:
        await today.liangmai.close()
        await today.engine.dispose()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True)
    parser.add_argument('--through')
    parser.add_argument('--codes', nargs='+', default=[], help='仅处理所列北交所代码')
    parser.add_argument('--rpm', type=int, choices=range(1,11), default=10)
    return parser.parse_args(argv)


if __name__ == '__main__':
    try:
        asyncio.run(cli(parse_args()))
    except Exception as exc:
        print('当日北证5分钟补齐停止', type(exc).__name__, file=sys.stderr)
        sys.exit(1)
