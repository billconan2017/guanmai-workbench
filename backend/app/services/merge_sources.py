"""Completed A-share 1m candles, keyed by exchange symbol and Shanghai END label.

The raw collectors retain their independent evidence. This derived store never
writes a PG observation, reclassifies a quote as a candle or backdates a fill.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3

from app.services.data_evidence import SH, quote_time

SOURCE_PRIORITY = ('liangmai', 'youzi', 'sina')
# Capability-specific lists: official membership is not a minute source.
SOURCE_PRIORITIES = {
    'minute': SOURCE_PRIORITY,
    'industry': ('fuyao', 'ths_local'),
    'daily': ('liangmai', 'fuyao'),
    'auction': ('liangmai', 'youzi', 'fuyao'),
    'limit_pool': ('liangmai', 'fuyao', 'youzi'),
}
PRICES = ('open', 'high', 'low', 'close')
log = logging.getLogger(__name__)


def stock_symbol(code):
    """Bare codes belong to the stock universe only. Never strip a supplied exchange."""
    if re.fullmatch(r'[0-9]{6}\.(SH|SZ|BJ)', str(code)):
        return code
    if not re.fullmatch(r'[0-9]{6}', str(code)):
        raise ValueError('invalid stock symbol')
    from app.chart_feed.sina_realtime import _symbol
    symbol = _symbol(code)
    if not symbol:
        raise ValueError('unknown stock exchange')
    return code + '.' + symbol[:2].upper()


def _number(x):
    n = float(x)
    if not math.isfinite(n) or n < 0:
        raise ValueError('invalid price or quantity')
    return n


def candle(*, symbol, ts, src, fetched_at, open, high, low, close, volume_lots,
           amount_yuan, source=None, auction_included=False, adjust='n'):
    """Common schema, yuan and lots. An unavailable volume remains null."""
    symbol = stock_symbol(symbol)
    t, seen = quote_time(ts), quote_time(fetched_at)
    if (not t or not seen or seen < t or t.second or t.microsecond
            or not (931 <= t.hour*100+t.minute <= 1130 or 1301 <= t.hour*100+t.minute <= 1500)):
        raise ValueError('not a completed exchange minute')
    if adjust != 'n':
        raise ValueError('1m adjustment mismatch')
    o,h,l,c = map(_number, (open, high, low, close))
    if not 0 < l <= min(o,c) <= max(o,c) <= h:
        raise ValueError('invalid OHLC')
    v = None if volume_lots is None else _number(volume_lots)
    a = None if amount_yuan is None else _number(amount_yuan)
    if v is not None and a is not None and (v == 0) != (a == 0):
        raise ValueError('volume and amount disagree')
    return dict(symbol=symbol, code=symbol[:6], ts=t.strftime('%Y-%m-%d %H:%M:%S'),
                open=o, high=h, low=l, close=c, volume_lots=v, amount_yuan=a,
                src=src, source=source or src, fetched_at=seen.isoformat(timespec='microseconds'),
                quality='ok' if src == 'liangmai' else 'backfill', adjust=adjust,
                auction_included=bool(auction_included and (t.hour,t.minute)==(9,31)))


def merge_sources(rows, *, priority=SOURCE_PRIORITY):
    """Pure one-key reduction. Never add the volume of competing feeds."""
    if len(set(priority)) != len(priority) or not priority:
        raise ValueError('invalid priority')
    versions = {}
    key = None
    for row in rows:
        if row['src'] not in priority or row.get('quality') not in ('ok','backfill',None):
            raise ValueError('invalid source or quality')
        b = candle(**{k:row[k] for k in (*PRICES,'symbol','ts','src','source','adjust',
                                         'volume_lots','amount_yuan','fetched_at','auction_included') if k in row})
        if key is not None and key != (b['symbol'], b['ts']):
            raise ValueError('mixed symbols or minutes')
        key = b['symbol'], b['ts']
        prior = versions.get(b['src'])
        if not prior or b['fetched_at'] > prior['fetched_at']:
            versions[b['src']] = b
        elif b['fetched_at'] == prior['fetched_at'] and b != prior:
            raise ValueError('ambiguous same-source revision')
    if not versions:
        return None, []
    winner, *others = (versions[s] for s in priority if s in versions)
    conflicts = []
    for other in others:
        # Exactly 0.5% is not a conflict, including for prices like 10.05/10.
        fields = [k for k in PRICES if abs(Decimal(str(other[k])) - Decimal(str(winner[k])))
                  > Decimal(str(winner[k])) * Decimal('0.005')]
        if fields:
            conflicts.append(dict(symbol=winner['symbol'], ts=winner['ts'], chosen=winner['src'],
                                  rejected=other['src'], fields=fields, winner=winner, alternative=other))
    return winner, conflicts


def _path(root):
    root = root or os.environ.get("GUANMAI_MERGE_ROOT")
    if root is None:
        chart_root = os.environ.get('GUANMAI_CHART_ROOT')
        root = (Path(chart_root).parent if chart_root else Path.home()/'.local/share/guanmai/warehouse')/'derived'
    return Path(root)/'merge.sqlite3'


_SCHEMA = """
CREATE TABLE IF NOT EXISTS minute_inputs (
    day TEXT NOT NULL, symbol TEXT NOT NULL, ts TEXT NOT NULL, src TEXT NOT NULL,
    fetched_at TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(day,symbol,ts,src)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minute_versions (
    day TEXT NOT NULL, symbol TEXT NOT NULL, ts TEXT NOT NULL, src TEXT NOT NULL,
    fetched_at TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(day,symbol,ts,src,fetched_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minute_publications (
    day TEXT NOT NULL, symbol TEXT NOT NULL, ts TEXT NOT NULL, fetched_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(day,symbol,ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS data_conflicts (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, ts TEXT NOT NULL,
    chosen TEXT NOT NULL, rejected TEXT NOT NULL, fields TEXT NOT NULL,
    winner TEXT NOT NULL, alternative TEXT NOT NULL, logged_at TEXT NOT NULL,
    UNIQUE(symbol,ts,winner,alternative)
);
CREATE TRIGGER IF NOT EXISTS conflicts_no_update BEFORE UPDATE ON data_conflicts
BEGIN SELECT RAISE(ABORT, 'append only'); END;
CREATE TRIGGER IF NOT EXISTS conflicts_no_delete BEFORE DELETE ON data_conflicts
BEGIN SELECT RAISE(ABORT, 'append only'); END;
"""


def _json(obj):
    return json.dumps(obj, allow_nan=False, separators=(',',':'), sort_keys=True)


def _unpack(record):
    return dict(json.loads(record[1]), fetched_at=record[0])


def publish(rows, *, root=None):
    """One bounded collector batch. No full-warehouse scans or duplicate revisions."""
    groups = {}
    for row in rows:
        groups.setdefault((row['symbol'],row['ts'],row['src']),[]).append(row)
    if not groups:
        return {}
    path = _path(root)
    path.parent.mkdir(parents=True,exist_ok=True)
    changed = {}
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(_SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        touched = set()
        for group in groups.values():
            bar, _ = merge_sources(group)
            symbol, ts = bar['symbol'], bar['ts']
            key = ts[:10], symbol, ts
            seen = bar.pop('fetched_at')
            # A full-session endpoint returns old candles again every minute.
            # Preserve the first arrival of an unchanged revision.
            updated = db.execute("""
                INSERT INTO minute_inputs VALUES (?,?,?,?,?,?)
                ON CONFLICT(day,symbol,ts,src) DO UPDATE SET
                    fetched_at=excluded.fetched_at, payload=excluded.payload
                WHERE excluded.fetched_at>minute_inputs.fetched_at
                  AND excluded.payload<>minute_inputs.payload
            """, (*key,bar['src'],seen,_json(bar)))
            if updated.rowcount:
                db.execute('INSERT INTO minute_versions VALUES (?,?,?,?,?,?)',
                           (*key,bar['src'],seen,_json(bar)))
                touched.add(key)
        for key in sorted(touched):
            inputs = db.execute('SELECT fetched_at,payload FROM minute_inputs WHERE day=? AND symbol=? AND ts=?',key)
            winner, conflicts = merge_sources(_unpack(row) for row in inputs)
            for conflict in conflicts:
                db.execute("""INSERT INTO data_conflicts(symbol,ts,chosen,rejected,fields,winner,alternative,logged_at)
                    VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(symbol,ts,winner,alternative) DO NOTHING""",
                    (conflict['symbol'],conflict['ts'],conflict['chosen'],conflict['rejected'],
                     _json(conflict['fields']),_json(winner),_json(conflict['alternative']),datetime.now(SH).isoformat()))
            stamp = winner.pop('fetched_at')
            result = db.execute('''INSERT INTO minute_publications VALUES (?,?,?,?,?)
                ON CONFLICT(day,symbol,ts) DO UPDATE SET
                    fetched_at=excluded.fetched_at, payload=excluded.payload
                WHERE minute_publications.payload<>excluded.payload''',
                (*key,stamp,_json(winner)))
            if result.rowcount:
                label='src_'+winner['src']
                changed[label] = changed.get(label,0)+1
    return changed


def _published(day, symbol=None, *, root=None, as_of=None, source=None):
    path = _path(root)
    if not path.is_file():
        return
    params = [str(day)]
    where = 'day=?'
    if symbol:
        where += ' AND symbol=?'
        params.append(stock_symbol(symbol))
    if source is not None:
        if source not in SOURCE_PRIORITY or not symbol or as_of is None:
            raise ValueError('source reads require a known symbol and receipt cutoff')
        where += ' AND src=?'
        params.append(source)
    if as_of is not None:
        at = quote_time(as_of)
        if not at:
            raise ValueError('invalid cutoff')
        where += ' AND fetched_at<=?'
        params.append(at.isoformat(timespec='microseconds'))
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='minute_publications'").fetchone():
            return
        if as_of is None:
            yield from db.execute(f"""SELECT fetched_at,payload FROM minute_publications
                                      WHERE {where} ORDER BY symbol,ts""",params)
        else:
            # A collector may commit later than another source with a newer
            # receipt. Rank only the versions actually known by the cutoff.
            rank = ' '.join(f'WHEN ? THEN {i}' for i in range(len(SOURCE_PRIORITY)))
            yield from db.execute(f"""SELECT fetched_at,payload FROM (
                SELECT symbol,ts,fetched_at,payload,
                    row_number() OVER (PARTITION BY symbol,ts
                        ORDER BY CASE src {rank} ELSE 999 END, fetched_at DESC) AS rn
                FROM minute_versions WHERE {where}
            ) WHERE rn=1 ORDER BY symbol,ts""",[*SOURCE_PRIORITY,*params])


def iter_session(day, *, root=None):
    """Stream the published session for bulk derivation, keeping a single read snapshot."""
    for row in _published(day,root=root):
        yield _unpack(row)


def read_bars(day, symbol=None, *, root=None, as_of=None, source=None):
    return [_unpack(row) for row in _published(day,symbol,root=root,as_of=as_of,source=source)]


def fingerprint(day, *, root=None):
    digest = hashlib.sha256()
    total = 0
    for stamp,payload in _published(day,root=root):
        digest.update((stamp+payload+'\n').encode())
        total += 1
    return digest.hexdigest() if total else ''


def _public_input(src, source, rows_by_code, day, now):
    for code, rows in rows_by_code.items():
        for r in rows:
            if (r.get('src',src)!=src or r.get('minute')!=r.get('source_at')
                    or str(r['minute'])[:10]!=day):
                continue
            yield candle(symbol=code, ts=r['minute'], src=src, source=source,
                         open=r['open'], high=r['high'], low=r['low'], close=r['price'],
                         volume_lots=r['volume'], amount_yuan=r['amount'],
                         fetched_at=r.get('fetched_at',now),
                         auction_included=r.get('auction_included',False))


async def _project(rows, day, codes):
    """The derived transaction is independent of the source evidence stores."""
    try:
        changes = await asyncio.to_thread(publish,rows)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        log.error('分钟合并写入失败 %s %s',day,type(exc).__name__)
        return {}
    if changes:
        try:
            from app.services.session_hot import hot
            hot.invalidate(day,codes)
        except Exception as exc:
            log.warning('分钟热层通知失败 %s %s',day,type(exc).__name__)
    return changes


async def publish_public(src,source,rows_by_code,day,now):
    if day != now.date().isoformat():
        return {}
    return await _project(_public_input(src,source,rows_by_code,day,now),day,tuple(rows_by_code))


async def publish_native(code,day,rows,received):
    if day != received.date().isoformat() or not rows:
        return {}
    from app.adapters.liangmai import normalized
    return await _project(normalized(code,day,rows,received),day,[code])
