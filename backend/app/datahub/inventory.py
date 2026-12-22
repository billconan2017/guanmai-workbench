"""Read the nightly inventory snapshot. Only the standalone reporting job scans the warehouse."""
import asyncio
import json
import os
import tempfile
from contextlib import closing
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pyarrow.parquet as pq
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.chart_feed.store import ParquetStore
from app.database import engine
from app.services import daily_warehouse, history_index
from app.services.data_evidence import SH
from app.services.market_minute_archive import archive_path

NAMES = ('daily_unified', 'history_index', 'wb_market_minute', 'minutes_market', 'tick_minutes', 'chart_1m', 'chart_5m',
         'chart_60m', 'warehouse_import', 'candidate_1m_revisions', 'archived_1m_revisions', 'tick_pulses')
RELATED = {'daily_unified': ('kline_vip_history',), 'wb_market_minute': ('market_minute', 'market_snapshot_all'),
           'minutes_market': ('market_minute_archive',), 'tick_minutes': ('market_tick_history',),
           'candidate_1m_revisions': ('calibration_1m',), 'tick_pulses': ('tick_pulse',)}


def record(name, rows=None, last=None, *, status=None, **extra):
    return dict(dataset=name, local_rows=rows, last_local_at=last, source='local',
                status=status or ('ready' if rows else 'missing'), gap=None, **extra)


def _chart_group(name, paths):
    """Read parquet footers concurrently: a full-market warehouse holds hundreds of
    thousands of partitions and serial HDD reads would take minutes."""
    def one(file):
        try:
            n = pq.read_metadata(file).num_rows
            day = file.parent.name.removeprefix('date=')
            return (n, day if n else None, False)
        except (OSError, ValueError):
            return (0, None, True)
    total, unreadable, last = 0, 0, None
    with ThreadPoolExecutor(max_workers=8) as pool:
        # Executor.map submits its entire input on Python 3.12. Bound the queue
        # so hundreds of thousands of footers never become live Future objects.
        files = iter(paths)
        while batch := list(islice(files, 256)):
            for n, day, bad in pool.map(one, batch):
                total += n
                unreadable += int(bad)
                if day:
                    last = max(day, last or day)
    return record(name,total,last,status='partial' if unreadable else None,unreadable_partitions=unreadable)


def disk_counts():
    # series is the canonical daily series. Overlapping windows and indexed source
    # revisions have separate semantics and must not be added to this count.
    path = daily_warehouse.ROOT / 'daily_unified.sqlite3'
    daily = record('daily_unified', 0)
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.5)) as db:
                groups = db.execute("""SELECT json_extract(payload,'$[#-1].t') AS last,
                    sum(json_array_length(payload)),count(*) FROM series
                    WHERE adjustment='f' GROUP BY last ORDER BY last""").fetchall()
                windows = (0, 0)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_windows'").fetchone():
                    windows = db.execute("""SELECT count(*),coalesce(sum(json_array_length(payload)),0)
                        FROM series_windows""").fetchone()
            last, _, current = groups[-1] if groups else (None,0,0)
            codes = sum(row[2] for row in groups)
            daily = record('daily_unified',sum(row[1] or 0 for row in groups),last,
                           status='partial' if current<codes else None, adjustment='f',
                           codes=codes, codes_through_latest=current, codes_behind_latest=codes-current,
                           window_codes=windows[0], window_rows=windows[1])
        except sqlite3.Error:
            daily = record('daily_unified', status='unreadable')
    try:
        index = history_index.summary()
        indexed = record('history_index', index.get('records', 0), index.get('end'),
                         status=index.get('status'), unit='source_rows')
    except (sqlite3.Error, OSError):
        indexed = record('history_index', status='unreadable')
    chart = ParquetStore().root
    root = archive_path(datetime.now(SH).date()).parent.parent
    parts = [daily, indexed]
    groups = [('chart_1m', chart.glob('date=*/??????-1m.parquet')),
              ('chart_5m', chart.glob('date=*/??????-5m.parquet')),
              ('chart_60m', chart.glob('date=*/??????-60m.parquet')),
              ('minutes_market', root.glob('????-??-??/minute.parquet')),
              ('tick_minutes', (root/'ticks').glob('????-??-??/minute.parquet')),
              ('archived_1m_revisions', (root/'calibrated').glob('????-??-??/minute.parquet'))]
    parts.extend(_chart_group(name, paths) for name, paths in groups)
    try:
        report = json.loads((chart/'import_report.json').read_text())
        totals = report.get('totals', {})
        span = report.get('days') or []
        parts.append(record('warehouse_import', totals.get('imported'), report.get('finished_at'),
                            status='ready' if not totals.get('error') else 'partial',
                            scope='netdisk_zip+pg_evidence', sessions=report.get('sessions'),
                            codes=report.get('codes'), frequencies=report.get('frequencies'),
                            window=span, skipped=totals.get('skipped'), errors=totals.get('error', 0)))
    except (OSError, ValueError):
        parts.append(record('warehouse_import', status='missing'))
    return parts


async def measure():
    parts = await asyncio.to_thread(disk_counts)
    try:
        async with engine.connect() as db:
            # Count the most recent session using its PK range, regardless of
            # whether the service is opened on a weekend or during a holiday.
            latest = (await db.execute(text("""SELECT count(*) AS n,max(source_at) AS at,max(trade_date) AS day
                FROM v_minute_ok WHERE trade_date=(SELECT max(trade_date) FROM v_minute_ok)"""))).one()
            gaps = dict((await db.execute(text('SELECT dataset,count(*) FROM data_gaps GROUP BY dataset'))).all())
        parts.append(record('wb_market_minute', latest.n, latest.at.isoformat() if latest.at else None,
                            scope='latest_session', day=str(latest.day) if latest.day else None))
    except SQLAlchemyError:
        parts.append(record('wb_market_minute',status='unreadable'))
        gaps = None
    for name,table,verified in (('candidate_1m_revisions','wb_market_minute_calibration','volume_lots IS NOT NULL'),
                                ('tick_pulses','wb_tick_pulse',"quality='verified'")):
        try:
            async with engine.connect() as db:
                summary=(await db.execute(text(f"""SELECT count(*) AS n,max(observed_at) AS seen,
                    count(*) FILTER (WHERE {verified}) AS verified FROM {table}
                    WHERE trade_date=(SELECT max(trade_date) FROM {table})"""))).one()
            parts.append(record(name,summary.n,summary.seen.isoformat() if summary.seen else None,
                                scope='latest_session',verified_rows=summary.verified,
                                status='partial' if summary.verified<summary.n else None))
        except SQLAlchemyError:
            parts.append(record(name,status='unreadable'))
    for item in parts:
        if gaps is not None:
            item['gap'] = dict(registered=sum(gaps.get(k,0) for k in RELATED.get(item['dataset'], (item['dataset'],))))
            if 'codes_behind_latest' in item:
                item['gap']['codes_behind_latest'] = item['codes_behind_latest']
            if 'unreadable_partitions' in item:
                item['gap']['unreadable_partitions'] = item['unreadable_partitions']
    return parts


MAX_REPORT_AGE = timedelta(hours=26)


def snapshot_path():
    return Path(os.environ.get('GUANMAI_INVENTORY_SNAPSHOT') or
                Path.home()/'.local/share/guanmai/health/dataset-inventory.json')


def validated_rows(report):
    if not isinstance(report, dict) or report.get('version') != 1:
        raise ValueError('unknown inventory snapshot format')
    checked = datetime.fromisoformat(report['checked_at'])
    rows = report['datasets']
    if (checked.utcoffset() is None or not isinstance(rows, list) or len(rows) != len(NAMES)
            or {row['dataset'] for row in rows} != set(NAMES)
            or any('local_rows' not in row or 'status' not in row for row in rows)):
        raise ValueError('incomplete inventory snapshot')
    return checked, rows


class DatasetInventory:
    def read(self):
        try:
            report = json.loads(snapshot_path().read_text(encoding='utf-8'))
            checked, rows = validated_rows(report)
        except FileNotFoundError:
            return [record(name, status='missing', checked_at=None, snapshot_status='missing',
                           reason='等待首次夜间仓库盘点') for name in NAMES]
        except (OSError, ValueError, TypeError, KeyError):
            return [record(name, status='unreadable', checked_at=None, snapshot_status='unreadable',
                           reason='仓库盘点快照不可读') for name in NAMES]

        age = datetime.now(SH) - checked
        stale = age < timedelta(0) or age > MAX_REPORT_AGE
        return [dict(row, checked_at=checked.isoformat(), measured_status=row['status'],
                     status='stale' if stale else row['status'],
                     snapshot_status='stale' if stale else 'ready') for row in rows]


inventory = DatasetInventory()


async def publish_snapshot():
    rows = await measure()
    report = dict(version=1, checked_at=datetime.now(SH).isoformat(), datasets=rows)
    validated_rows(report)
    path = snapshot_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            json.dump(report, tmp, ensure_ascii=False, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
    return report
