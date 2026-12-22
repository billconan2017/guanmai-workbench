"""Consolidate purchased-vendor receipts and netdisk archives into the local bar warehouse.

The chart read path only reads the warehouse. This importer is the single place
that turns raw sources (Baidu netdisk minute zips, PG vendor evidence) into
validated ParquetStore partitions, so every fetched bar is stored once and never
re-fetched from the netdisk or the vendor on a page view.

Usage (repository .venv):
  scripts/import_minute_warehouse.py --days 40                 # recent sessions, all symbols
  scripts/import_minute_warehouse.py --start 2026-01-01 --end 2026-12-11 --workers 8
  scripts/import_minute_warehouse.py --days 40 --codes 000001,600519
  scripts/import_minute_warehouse.py --days 40 --frequencies 5m,60m --dry-run

Idempotent: a partition whose source fingerprint (ZIP revision plus any PG
contribution and the normalized content hash) is unchanged is skipped; changed sources re-import with
missing_only=False so corrections land. Live sessions are never touched here —
the collector owns today's bars.
"""
import argparse
import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import sys
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path(os.environ.get("GUANMAI_CONFIG", Path.home()/".config/guanmai/runtime.env")))
    if 'GUANMAI_STATE' in os.environ:
        os.environ.setdefault('PG_HOST', str(Path(os.environ['GUANMAI_STATE'])/'socket'))

from sqlalchemy import text

from app.chart_feed import local_zip
from app.chart_feed.models import BarBatch, check_code
from app.chart_feed.store import ParquetStore
from app.database import engine
from app.services.data_evidence import SH

FREQ_MINUTES = {'1m': 1, '5m': 5, '60m': 60}


def _log(msg):
    print(f"{datetime.now(SH).strftime('%H:%M:%S')} {msg}", flush=True)


def trading_days(start, end):
    """Weekdays inside the range; the exchange calendar filters holidays later."""
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    return [(a+timedelta(days=i)).isoformat() for i in range((b-a).days+1)
            if (a+timedelta(days=i)).weekday() < 5]


async def exchange_sessions(days):
    from app.services.market_session import stored_calendar
    try:
        calendar = set(await asyncio.wait_for(stored_calendar(), timeout=10))
    except Exception:
        calendar = set()
    if not calendar:
        # Fall back to the archived civil calendar; never invent a session.
        from app.chart_feed.local_minutes import _archived_calendar
        archived, _ = _archived_calendar()
        calendar = set(archived)
    return [d for d in days if not calendar or d in calendar]


def zip_source_days(interval):
    """{day: [(path, version), ...]} for every dated zip of one resolution.

    Both markets can publish the same session day; keep every path so the
    universe never loses Shanghai/Shenzhen names to a Beijing overwrite.
    Dated daily/monthly archives only; yearly rollups are read per symbol on
    demand by the chart path and are too large to enumerate per day here.
    """
    root = Path(os.environ.get('GUANMAI_MINUTE_ZIP_ROOT', local_zip.DEFAULT_ROOT))
    out = {}
    for market_dir in ('沪深股票', '北交所股票'):
        folder = root/market_dir/'每日更新'/f'{interval}分钟'
        if not folder.is_dir():
            continue
        for month in sorted(folder.iterdir()):
            if not month.is_dir() or len(month.name) != 7:
                continue
            for path in sorted(month.glob(f'????????_{interval}min.zip')):
                day = path.name[:8]
                day = f'{day[:4]}-{day[4:6]}-{day[6:]}'
                try:
                    st = path.stat()
                except OSError:
                    continue
                out.setdefault(day, []).append((path, (st.st_ino, st.st_mtime_ns, st.st_size)))
    return out


def _stamp_path(store, code, day, frequency):
    return store._path(code, day, frequency).with_suffix('.import.json')


def _source_stamp(store, code, day, frequency):
    from app.chart_feed.partition_index import PartitionIndex
    index = PartitionIndex.enabled_for(store.root, day)
    if index is not None:
        return index.load_stamp(code, frequency)
    try:
        return json.loads(_stamp_path(store, code, day, frequency).read_text())
    except (OSError, ValueError):
        return None


def _rows_from_zip(raw, code, day, frequency):
    rows = []
    for r in raw:
        if r['t'][:10] != day:
            continue
        rows.append(dict(code=code, date=day, time=r['t'], frequency=frequency,
                         source=r.get('source') or '本地归档', open=r['o'], high=r['h'],
                         low=r['l'], close=r['c'], previous_close=r.get('pc'),
                         volume_lots=r.get('v'), amount_yuan=r.get('a'),
                         cumulative_amount_yuan=None, cumulative_volume_lots=None,
                         avg_price=None))
    return rows


async def pg_evidence_days(code, days, interval):
    """Native vendor receipts already persisted in PG for this symbol/window."""
    from app.chart_feed.local_minutes import _keys
    from app.services import five_day_chart as minute
    keys = _keys(code, interval)
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""SELECT trade_date,payload,fetched_at FROM wb_evidence
            WHERE api=ANY(:keys) AND trade_date=ANY(:days) AND status IN ('ready','local')
            ORDER BY fetched_at"""), dict(keys=keys, days=days))).all()
    out = {}
    for trade_date, payload, fetched_at in rows:
        day = trade_date.isoformat() if hasattr(trade_date, 'isoformat') else str(trade_date)
        bars = minute.bars_by_day(payload, [day], interval, datetime.now(SH))
        if bars.get(day):
            out[day] = (bars[day], fetched_at.isoformat())
    return out


def _rows_from_pg(bars, code, day, frequency):
    rows = []
    for hm in sorted(bars):
        r = bars[hm]
        rows.append(dict(code=code, date=day, time=r['t'].replace('T', ' ')[:19], frequency=frequency,
                         source=r.get('source') or 'kline_history', open=r['o'], high=r['h'],
                         low=r['l'], close=r['c'], previous_close=r.get('pc'),
                         volume_lots=r.get('v'), amount_yuan=r.get('a'),
                         cumulative_amount_yuan=None, cumulative_volume_lots=None,
                         avg_price=None))
    return rows


def import_partition(store, code, day, frequency, rows, stamp, *, dry_run=False):
    """Upsert one (code,day,frequency) partition; returns 'imported'|'skipped'|'empty'.

    The skip decision uses the SOURCE fingerprint only (zip revision / PG
    fetched_at): observed_at records the real landing instant of the first
    import and must not make an unchanged source look new on every run.
    """
    if not rows:
        return 'empty'
    stamp = dict(stamp)
    if any(row.get('date') != day for row in rows):
        raise ValueError("导入日期与分区不一致")
    pg = stamp.get('origin') == 'pg_evidence'
    if pg:
        # A PG timestamp proves availability only when a real receipt exists.
        if not stamp.get('fetched_at'):
            raise ValueError("缺少数据库收件时间")
        stamp['observed_at'] = stamp['fetched_at']
    previous = _source_stamp(store, code, day, frequency)
    if not pg:
        # Do not republish a million existing single-source sidecars just to
        # add an optional digest. Changed revisions always acquire a digest.
        if not (isinstance(previous, dict) and 'content_hash' not in previous
                and stamp.get('revision') and _source_identity(previous) == _source_identity(stamp)):
            from app.chart_feed.partition_index import rows_fingerprint
            stamp['content_hash'] = rows_fingerprint(rows)
    if (_source_identity(previous) == _source_identity(stamp)
            and store._path(code, day, frequency).is_file()):
        return 'skipped'
    if dry_run:
        return 'imported'
    if not pg:
        stamp.update(observed_at=datetime.now(SH).isoformat(), observed_kind='import_time',
                     first_received='unknown')
    quality = dict(observed_at=stamp['observed_at'], warnings=[],
                   observed_kind='receipt' if pg else 'import_time')
    batch = BarBatch(code, frequency, rows, quality)
    # The publication and its receipt must be serialized by the SAME flock.
    changed = store.upsert(batch, import_stamp=stamp)
    if not changed and _source_identity(_source_stamp(store, code, day, frequency)) != _source_identity(stamp):
        return 'skipped'
    return 'imported'


def _source_identity(stamp):
    """Only inputs participate. Repeated local landing clocks are irrelevant."""
    if not isinstance(stamp, dict):
        return None
    return tuple(stamp.get(k) for k in ('origin', 'revision', 'fetched_at', 'content_hash'))


def _combine_sources(code, day, frequency, archive, receipt):
    """One publish per key. Keep native ZIP labels and fill only gaps from PG.

    A partial receipt cannot promote an entire archive to point-in-time data.
    Keep the supplemental receipt on the stamp for audit, not for strict replay.
    """
    pg_rows = _rows_from_pg(receipt[0], code, day, frequency) if receipt else []
    if not archive:
        return pg_rows, dict(origin='pg_evidence', fetched_at=receipt[1])
    rows = _rows_from_zip(archive, code, day, frequency)
    stamp = dict(origin='netdisk_zip', revision=max(r.get('source_fetched_at') or '' for r in archive))
    present = {r['time'] for r in rows}
    additions = [r for r in pg_rows if r['time'] not in present]
    if additions:
        stamp.update(fetched_at=receipt[1], supplemental_times=[r['time'] for r in additions])
        rows.extend(additions)
    return rows, stamp


async def import_symbol(code, days, frequencies, store, *, dry_run=False, today=None):
    stats = defaultdict(int)
    today = today or datetime.now(SH).date().isoformat()
    past = [d for d in days if d < today]
    if not past:
        return stats
    for frequency in frequencies:
        interval = FREQ_MINUTES[frequency]
        by_day = defaultdict(list)
        if interval in local_zip.GRIDS:
            raw = await asyncio.to_thread(local_zip.read_bars, code, past, interval)
            for r in raw:
                by_day[r['t'][:10]].append(r)
        evidence = await pg_evidence_days(code, past, interval)
        for day in sorted((by_day.keys() | evidence.keys()).intersection(past)):
            rows, stamp = _combine_sources(code, day, frequency, by_day.get(day), evidence.get(day))
            stats[import_partition(store, code, day, frequency, rows, stamp, dry_run=dry_run)] += 1
    return stats


async def run(args):
    store = ParquetStore()
    end = args.end or (datetime.now(SH).date()-timedelta(days=1)).isoformat()
    if args.days:
        start = (date.fromisoformat(end)-timedelta(days=args.days*2)).isoformat()
        days = trading_days(start, end)[-args.days:]
    else:
        days = trading_days(args.start, end)
    days = await exchange_sessions(days)
    if not days:
        _log('没有可导入的交易日')
        return
    if args.codes:
        codes = [check_code(c.strip()) for c in args.codes.split(',') if c.strip()]
    else:
        # Universe = members of every dated zip in the window (not just the newest
        # three): delisted or long-suspended names must not disappear. Yearly
        # rollups are read per symbol on demand by the chart path, never enumerated.
        import zipfile
        codes = set()
        for frequency in args.frequencies.split(','):
            interval = FREQ_MINUTES[frequency]
            source = zip_source_days(interval)
            for day in days:
                for path, _ in source.get(day, ()):
                    try:
                        with zipfile.ZipFile(path) as z:
                            for name in z.namelist():
                                code = name[:-4].split('_')[0][-6:]
                                if code.isdigit() and len(code) == 6:
                                    codes.add(code)
                    except Exception as exc:
                        _log(f'读取 {path.name} 成员失败: {exc}')
        codes = sorted(codes)
    _log(f'导入 {len(codes)} 只 × {len(days)} 日 × {args.frequencies} → {store.root}')
    lock_path = store.root/'.import.lock'
    store.root.mkdir(parents=True, exist_ok=True)
    with lock_path.open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _log('已有导入在运行，退出')
            return
        sem = asyncio.Semaphore(args.workers)
        totals = defaultdict(int)
        done = 0
        started = monotonic()

        async def one(code):
            nonlocal done
            async with sem:
                try:
                    stats = await import_symbol(code, days, args.frequencies.split(','), store,
                                                dry_run=args.dry_run)
                except Exception as exc:
                    stats = {'error': 1}
                    _log(f'{code} 导入失败: {type(exc).__name__}: {exc}')
                for k, v in stats.items():
                    totals[k] += v
                done += 1
                if done % 200 == 0 or done == len(codes):
                    _log(f'进度 {done}/{len(codes)} imported={totals["imported"]} '
                         f'skipped={totals["skipped"]} empty={totals["empty"]} error={totals["error"]} '
                         f'({monotonic()-started:.0f}s)')

        await asyncio.gather(*(one(c) for c in codes))
        _log(f'完成: {dict(totals)} 用时 {monotonic()-started:.0f}s')
        report = dict(finished_at=datetime.now(SH).isoformat(), days=[days[0], days[-1]],
                      sessions=len(days), codes=len(codes), frequencies=args.frequencies,
                      totals=dict(totals), dry_run=args.dry_run)
        out = store.root/'import_report.json'
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--days', type=int, help='最近N个交易日（与--start/--end二选一）')
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--codes', help='逗号分隔六位代码；缺省=最新日zip内全部成员')
    parser.add_argument('--frequencies', default='5m,60m')
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if not args.days and not args.start:
        parser.error('需要 --days 或 --start')
    for frequency in args.frequencies.split(','):
        if frequency not in FREQ_MINUTES:
            parser.error(f'未知周期 {frequency}')
    asyncio.run(run(args))


if __name__ == '__main__':
    main()