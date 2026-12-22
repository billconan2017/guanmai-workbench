"""Point-in-time attribution for single-packet signed qfq candles used by charts only."""
from bisect import bisect_left
from datetime import date
import json
import re

import pyarrow as pa
import pyarrow.parquet as pq

from app.liangmai.parsing import number
from app.services import daily_warehouse
from app.services.history_repair import atomic_file


def path_for(code):
    if not re.fullmatch(r'[0-9]{6}', code):
        raise ValueError('invalid chart symbol')
    return daily_warehouse.ROOT / 'chart_daily_revisions' / f'{code}.parquet'


def check_signed(raw, code, end):
    """The caller has checked identity/adjustment. A zero OHLC halt has no candle."""
    bars = {}
    suspended = set()
    for row in raw:
        raw_day = str(row.get('t') or '')
        if len(raw_day) not in (8, 10):
            raise ValueError('unexpected daily timestamp')
        day = date.fromisoformat(raw_day).isoformat()
        if day > end or str(row.get('interval', 'd')).lower() not in ('d', 'day', 'daily'):
            raise ValueError('outside requested daily window')
        vals = {k: number(row.get(k)) for k in ('o', 'h', 'l', 'c', 'v', 'a', 'pc', 'sf')}
        o, h, low, close = (vals[k] for k in ('o', 'h', 'l', 'c'))
        if vals['sf'] == 1 and (o, h, low, close) == (0, 0, 0, 0):
            if day in bars:
                raise ValueError('conflicting suspension and candle')
            suspended.add(day)
            continue
        if None in (o, h, low, close, vals['v'], vals['a']) or not low <= min(o, close) <= max(o, close) <= h:
            raise ValueError('invalid signed daily OHLC')
        if min(vals['v'], vals['a']) < 0 or (h == low == 0 and vals['a'] == vals['v'] == 0):
            raise ValueError('unverified signed daily turnover or empty candle')
        bar = {'t': day, **vals}
        if day in suspended or (day in bars and bar != bars[day]):
            raise ValueError('conflicting signed daily records')
        bars[day] = bar
    return bars, suspended


def read(code, cutoff=None):
    path = path_for(code)
    if not path.is_file():
        return None
    table = pq.ParquetFile(path).read()
    meta = json.loads(table.schema.metadata[b'guanmai_chart_revision'])
    if meta['code'] != code or meta['adjustment'] != 'f' or meta['usage'] != 'chart_only':
        raise ValueError('unexpected signed chart metadata')
    bars = table.to_pylist()
    if cutoff:
        bars = bars[:bisect_left(bars, cutoff, key=lambda b: b['t'])]
    return ((bars, meta['received_at']), meta) if bars else None


def publish(code, bars, suspended, required, archive_days, received, through, api):
    missing = required - bars.keys() - suspended
    # A certification of a suspension cannot replace a previously observed OHLC date.
    missing |= archive_days - bars.keys()
    if missing:
        raise ValueError('partial_single_vintage: ' + ','.join(sorted(missing)[:12]))
    if not bars or not any(b['l'] <= 0 for b in bars.values()):
        raise ValueError('signed chart source has no signed daily values')
    previous = read(code)
    if previous and (previous[1]['through'] > through or {b['t'] for b in previous[0][0]} - bars.keys()):
        raise ValueError('signed chart would lose a prior trading date')
    ordered = [bars[d] for d in sorted(bars)]
    meta = dict(code=code, adjustment='f', usage='chart_only', source_api=api, source='liangmai',
                received_at=received, through=through, first=ordered[0]['t'], last=ordered[-1]['t'],
                count=len(ordered), source_packets=1, suspended=sorted(suspended), archive_dates_checked=len(archive_days))
    schema = pa.schema([('t', pa.string()), *((k, pa.float64()) for k in ('o', 'h', 'l', 'c', 'v', 'a', 'pc', 'sf'))],
                       metadata={b'guanmai_chart_revision': json.dumps(meta).encode()})
    table = pa.Table.from_pylist(ordered, schema=schema)
    with atomic_file(path_for(code)) as tmp:
        pq.write_table(table, tmp, compression='zstd')
    return len(ordered)
