"""Offline, read-only reconciliation of the 102-session audit. No publish mode.

Only inspect the small turnover sidecars, precomputed gap keys and narrowly
matched archive rows. Never allocate a daily/5m total into a 1m bar. All
results are post-hoc review artifacts, not execution or backtest observations.
"""
import csv
from collections import Counter, defaultdict
from datetime import date, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.chart_feed import minute_pack, turnover
from app.market_hours import time_grid

SH = ZoneInfo('Asia/Shanghai')
GRID = time_grid(1)
MINUTES = set(GRID[1:])
BARS = tuple(turnover.PRICES)
HOME = Path.home()
WAREHOUSE = HOME / '.local/share/guanmai/warehouse'
AUDIT = HOME / '.local/share/guanmai/research/turnover'
PRIOR = HOME / '.local/share/guanmai/research/repair'
OUTPUT = HOME / '.local/share/guanmai/research/backfill/历史缺口复核'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(entries):
    result = {}
    for k, value in entries:
        require(k not in result, 'duplicate JSON key')
        result[k] = value
    return result


def symbol(code):
    require(isinstance(code, str) and re.fullmatch(r'(?:00|30|60|68|43|83|87|88|92)[0-9]{4}', code),
            'invalid A-share code')
    return code + ('.SH' if code.startswith('6') else '.SZ' if code.startswith(('0', '3')) else '.BJ')


def rows(filename):
    with filename.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def remaining(day, original, fixes, absent):
    """Match the saved pre-repair keys with recorded repairs. Do not count 09:30."""
    require(date.fromisoformat(day).isoformat() == day, 'bad session day')
    todo = {}
    for code, points in original.items():
        symbol(code)
        for hm, source in points.items():
            require(hm in GRID and source in {'netdisk_zip', 'kline_vip_history', '本地归档原生1分钟'},
                    'unknown source or time')
            if hm in MINUTES:
                todo[code, hm] = (source, 'both_missing')
    seen = set()
    for row in fixes:
        c, stamp = row['code'], row['time']
        symbol(c)
        hm = stamp[11:16]
        require(stamp == day+' '+hm+':00' and hm in GRID and (c, hm) not in seen, 'bad sidecar timestamp')
        seen.add((c, hm))
        if hm == '09:30' or (c, hm) not in todo:
            continue  # sidecar can include stocks outside the audited, non-halted universe
        require(todo[c, hm][0] == row['source'], 'mismatched sidecar origin')
        v, a = row['volume_lots'], row['amount_yuan']
        require(a is not None and math.isfinite(a) and a >= 0, 'invalid amount')
        if row['kind'] == 'rounded_lots':
            require(v is None and a > 0, 'estimated size cannot be counted')
            todo[c, hm] = (row['source'], 'volume_missing')
        else:
            require(row['kind'] in ('day', 'bucket', 'zero_pair') and v is not None and
                    math.isfinite(v) and v >= 0 and (v == 0) == (a == 0), 'invalid turnover pair')
            del todo[c, hm]
    for c, hm in absent:
        symbol(c)
        require(hm in MINUTES and (c, hm) not in todo, 'bad or duplicate absent key')
        todo[c, hm] = ('absent', 'bar_missing')
    return todo


def index_gaps():
    expected = rows(AUDIT/'102日最终视图复核.csv')
    table = {row['日期']: row for row in expected}
    require(len(table) == len(expected) == 102, 'wrong reference period')
    absent = defaultdict(list)
    for r in rows(PRIOR/'102日非停牌缺分钟.csv'):
        require(r['日期'] in table and r['日线有成交'] == '1' and r['缺根数'] == '1', 'invalid time gap')
        absent[r['日期']].append((r['代码'], r['缺时刻']))
    day_rows, gaps = [], {}
    seen = set()
    for line in (AUDIT/'amount_holes.jsonl').read_text().splitlines():
        obj = json.loads(line, object_pairs_hook=unique)
        day = obj['d']
        require(day in table and day not in seen, 'unverified day')
        seen.add(day)
        packed = minute_pack.pack_path(WAREHOUSE/'chart_bars', day)
        side = packed.with_name('turnover.parquet')
        version = turnover.signature(side)
        with pq.ParquetFile(side) as f:
            receipt = turnover.receipt(f, day)
            require(list(turnover.signature(packed)) == receipt['pack'] == obj['signature'], 'stale audit')
            todo = remaining(day, obj['missing'], f.read(use_threads=False).to_pylist(), absent[day])
        require(version == turnover.signature(side), 'turnover changed during read')
        counts = Counter(kind for source, kind in todo.values())
        stock_days = len({c for c, hm in todo})
        row = table[day]
        for kind, key in [('both_missing','有时标量额皆缺分钟'), ('volume_missing','有额缺量分钟'),
                          ('bar_missing','无时标分钟')]:
            require(counts[kind] == int(row['之后_'+key]), f'{day} changed {kind}')
        require(stock_days == int(row['之后_股日'])-int(row['之后_量额均完整股日']), 'stock-day mismatch')
        n = int(row['之后_股日'])
        require(int(row['之后_应有分钟']) == n*len(MINUTES) and
                int(row['之后_缺量或额分钟含无时标']) == len(todo), 'wrong denominator')
        day_rows.append(dict(day=day, stock_days=n, incomplete_stock_days=stock_days, gaps=len(todo),
                             volume_missing=counts['volume_missing'], both_missing=counts['both_missing'],
                             bar_missing=counts['bar_missing']))
        gaps.update({(day,c,hm): value for (c,hm),value in todo.items()})
    require(seen == set(table), 'missing partitions')
    return sorted(day_rows, key=lambda row:row['day']), gaps


def check_native(key, source_row, target, packed, bucket, bucket_rows):
    """Require exact keys and two original measured volumes. Reject bad prices/units."""
    day, code, hm = key
    symbol(code)
    require(hm in MINUTES and date.fromisoformat(day).isoformat() == day, 'off grid')
    at = datetime.fromisoformat(day+'T'+hm+':00+08:00')
    r = source_row
    require(r['code'] == code and r['trade_date'] == at.date() and r['minute'] == at and
            r['source_api'] == 'kline_vip_history' and r['quality'] == 'calibrated' and
            at <= r['observed_at'] <= datetime.now(SH), 'not an original calibrated receipt')
    p = tuple(float(r[k]) for k in ('open','high','low','price'))
    require(all(math.isfinite(x) for x in p) and 0 < p[2] <= min(p[0],p[3]) <= max(p[0],p[3]) <= p[1],
            'invalid prices')
    for bar, source in [(target, 'kline_vip_history'), (packed, 'netdisk_zip')]:
        require(bar['code'] == code and bar['date'] == day and bar['time'] == day+' '+hm+':00'
                and bar['source'] == source and bar['frequency'] == '1m'
                and tuple(bar[k] for k in BARS) == p, 'bar identity/price mismatch')
    require(target['volume_lots'] is None and target['amount_yuan'] is None, 'overwrite forbidden')
    lots, yuan = packed['volume_lots'], packed['amount_yuan']
    require(lots and lots > 0 and lots == r['volume_native'] and yuan and yuan > 0
            and math.isfinite(lots) and math.isfinite(yuan), 'native volume discrepancy')
    ix = GRID.index(hm)
    end = ((ix + 4)//5)*5
    times = [day+' '+t+':00' for t in GRID[end-4 if end>5 else 0:end+1]]
    require([b['time'] for b in bucket_rows] == times and packed in bucket_rows and
            all(b['code'] == code and b['date'] == day and b['frequency'] == '1m'
                and b['source'] == 'netdisk_zip' for b in bucket_rows), 'wrong 1m window')
    require(bucket['time'] == times[-1] and bucket['date'] == day and bucket['code'] == code and
            bucket['frequency'] == '5m' and bucket['source'] == '本地归档原生5分钟' and
            all(all(b[k] is not None and math.isfinite(b[k]) and b[k] >= 0
                    for k in ('volume_lots','amount_yuan')) for b in bucket_rows)
            and sum(b['volume_lots'] for b in bucket_rows) == bucket['volume_lots'], '5m discrepancy')
    rollup = (bucket_rows[0]['open'], max(b['high'] for b in bucket_rows),
              min(b['low'] for b in bucket_rows), bucket_rows[-1]['close'])
    require(tuple(bucket[k] for k in BARS) == rollup and
            abs(sum(b['amount_yuan'] for b in bucket_rows) - bucket['amount_yuan']) <= 1,
            '5m price or amount discrepancy')
    # Never use a bucket to infer a missing quantity. Even an agreeing integer
    # lot field stays quarantined if the original 1m amount contradicts OHLC.
    consistent = p[2]*lots*100-1 <= yuan <= p[1]*lots*100+1
    paired = (r['volume_lots'] == lots and r['amount'] is not None and abs(float(r['amount'])-yuan) <= 1)
    return dict(day=day, symbol=symbol(code), minute=hm, low=p[2], high=p[1],
                observed_native=float(r['volume_native']), reported_pack_lots=lots, reported_pack_yuan=yuan,
                calibration_at=r['observed_at'].isoformat(), bucket_lots=bucket['volume_lots'],
                min_yuan=p[2]*lots*100, max_yuan=p[1]*lots*100,
                result='amount_outside_ohlc' if not consistent else 'verified_pair' if paired else 'unverified_pair')


def match_local(gaps):
    # Count only partitions intersecting the gap roster, not the entire archive.
    hits, checks = defaultdict(list), Counter(calibrated_hits=0, ticks_hits=0, five_hits=0)
    dates = {k[0] for k in gaps}
    for source in ('calibrated','ticks'):
        for f in sorted((WAREHOUSE/'minutes_market'/source).glob('????-??-??/minute.parquet')):
            day = f.parent.name
            if day not in dates:
                continue
            checks[source+'_days'] += 1
            with pq.ParquetFile(f) as pf:
                for row in pf.read(use_threads=False).to_pylist():
                    key = day,row['code'],row['minute'].astimezone(SH).strftime('%H:%M')
                    if key in gaps:
                        checks[source+'_hits'] += 1
                        if source == 'calibrated':
                            hits[key].append(row)
    # Five-day files are only a redundancy check. Do not promote chart caches.
    for f in sorted((WAREHOUSE/'chart_period').glob('??????/five/anchor=*.parquet')):
        if f.stem[7:] > max(dates) and (date.fromisoformat(f.stem[7:])-date.fromisoformat(max(dates))).days>20:
            continue
        checks['five_files'] += 1
        with pq.ParquetFile(f) as pf:
            for row in pf.read(columns=['code','trade_day','minute'], use_threads=False).to_pylist():
                if (row['trade_day'],row['code'],row['minute']) in gaps:
                    checks['five_hits'] += 1
    reviews = []
    for key, observed in sorted(hits.items()):
        if len(observed)!=1 or gaps[key] != ('kline_vip_history','both_missing'):
            checks['rejected_ambiguous'] += 1
            continue
        day, code, hm = key
        barroot = WAREHOUSE/'chart_bars'
        folder = barroot/('date='+day)
        bars, seen = minute_pack.read_packed(barroot,code,day)
        end = ((GRID.index(hm)+4)//5)*5
        window = bars[end-4 if end>5 else 0:end+1]
        def one(group, label):
            matches = [r for r in group if r['time'] == day+' '+label+':00']
            require(len(matches)==1, 'unavailable or duplicate target')
            return matches[0]
        def read(freq, label):
            with pq.ParquetFile(folder/(code+'-'+freq+'.parquet')) as pf:
                return one(pf.read(use_threads=False).to_pylist(),label)
        require([b['time'][11:16] for b in bars]==GRID and seen, 'bad day pack')
        result = check_native(key,observed[0],read('1m',hm),one(bars,hm),read('5m',GRID[end]),window)
        reviews.append(dict(result, pack_observed_at=seen, strict_allowed=False))
    return checks,reviews


def main():
    os.umask(0o077)
    days,gaps = index_gaps()
    sources,reviews = match_local(gaps)
    candidates = [v for v in reviews if v['result']=='verified_pair']
    total = sum(d['stock_days'] for d in days)
    summary = dict(as_of=datetime.now(SH).isoformat(), scope='saved_gap_index_plus_turnover_receipts',
                   first=days[0]['day'], last=days[-1]['day'], days=len(days), stock_days=total,
                   expected_stock_minutes=total*len(MINUTES),
                   incomplete_stock_days=sum(d['incomplete_stock_days'] for d in days),
                   missing_minutes=len(gaps), causes=dict(Counter(v for s,v in gaps.values())),
                   inventory=dict(sources), reviewed=len(reviews), qualified=len(candidates),
                   published=0, strict_allowed=False,
                   audit_sha256=hashlib.sha256((AUDIT/'amount_holes.jsonl').read_bytes()).hexdigest())
    OUTPUT.mkdir(mode=0o700,parents=True,exist_ok=True)
    folder=OUTPUT/datetime.now(SH).strftime('%H%M%S-%f')
    folder.mkdir(mode=0o700)
    for filename, data in [('逐日.csv',days), ('原生缺口.csv',[
            dict(day=d,symbol=symbol(c),minute=m,origin=s,reason=r) for (d,c,m),(s,r) in sorted(gaps.items())])]:
        with (folder/filename).open('x',newline='',encoding='utf-8-sig') as fp:
            writer=csv.DictWriter(fp,fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    for filename,data in [('核验摘要',summary),('争议证据',reviews),('候选补丁',candidates)]:
        (folder/(filename+'.json')).write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
    print(folder)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
