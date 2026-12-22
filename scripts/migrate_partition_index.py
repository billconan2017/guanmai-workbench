"""Stage-1 pilot: migrate one trading day's lock watermarks + import receipts
into the transactional per-day SQLite index, with shadow reconciliation,
cutover, crash-safe resume and rollback.

Subcommands
  survey    --day D                 read-only census of writers/sidecars/sizes
  shadow    --day D [--limit N]     build index (switched=0) + per-partition diff report
  cutover   --day D                 re-diff, fence writers via index switch, export manifest
  rollback  --day D                 sync index watermarks/receipts back to legacy sidecars,
                                    then flip the switch off (never moves a watermark back)
  verify    --day D [--limit N]     re-run the per-partition reconciliation on demand

All heavy Parquet reads are bounded by --workers threads. The per-partition
``.lock`` flock stays the mutex in both layouts; nothing here deletes sidecars.
"""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.chart_feed.models import check_day
from app.chart_feed.partition_index import (PartitionIndex, classify_stamp, market_of,
                                            rows_fingerprint, verified_through_of)
from app.chart_feed.store import ParquetStore, _read_file, _write_lock
from app.services.data_evidence import SH


def _log(msg):
    print(f"{datetime.now(SH).strftime('%H:%M:%S')} {msg}", flush=True)


def _report_dir(store, day):
    path = store.root / '_index' / 'reports' / f'date={day}'
    path.mkdir(parents=True, exist_ok=True)
    return path


def _parse_iso(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo else None
    except (TypeError, ValueError):
        return None


def partition_snapshot(store, day, stem):
    """Read one partition's data + both sidecars without taking the write lock
    (shadow phase is read-only; cutover re-checks under the flock)."""
    code, frequency = stem.rsplit('-', 1)
    path = store._path(code, day, frequency)
    rows, quality = _read_file(path)
    return record_from_legacy(code, frequency, day, rows, quality, path)


def record_from_legacy(code, frequency, day, rows, quality, path):
    """Build a partitions row + diff expectation from already-read data.

    Split out so PartitionIndex.self_heal can rebuild a row from a file it just
    read without shelling out here: one definition of the watermark,
    fingerprint and receipt rules for both paths.
    """
    lock_path = path.with_suffix('.lock')
    stamp_path = path.with_suffix('.import.json')
    lock_payload = None
    if lock_path.is_file():
        lock_payload = lock_path.read_bytes().decode('ascii', errors='replace').strip() or None
    stamp = None
    stamp_error = None
    if stamp_path.is_file():
        try:
            stamp = json.loads(stamp_path.read_text())
        except ValueError as exc:
            stamp_error = str(exc)
    anomalies = []
    if lock_payload and _parse_iso(lock_payload) is None:
        anomalies.append((code, frequency, 'corrupt_timestamp',
                          json.dumps({'kind': 'legacy_lock', 'value': lock_payload})))
    if quality.get('observed_at') and _parse_iso(quality['observed_at']) is None:
        anomalies.append((code, frequency, 'corrupt_timestamp',
                          json.dumps({'kind': 'legacy_quality', 'value': quality['observed_at']})))
    if stamp_error:
        anomalies.append((code, frequency, 'corrupt_stamp', stamp_error))
    stamp_observed, stamp_kind = classify_stamp(stamp)
    candidates = [(lock_payload, 'legacy_lock'),
                  (quality.get('observed_at'), 'legacy_quality')]
    if stamp_observed:
        candidates.append((stamp_observed, 'import_' + stamp_kind))
    best, best_kind, best_dt = None, 'missing', None
    for value, kind in candidates:
        parsed = _parse_iso(value)
        if parsed and (best_dt is None or parsed > best_dt):
            best, best_kind, best_dt = value, kind, parsed
    times = [r['time'] for r in rows]
    sources = sorted({r.get('source') or '' for r in rows})
    record = dict(code=code, frequency=frequency, market=market_of(code), asset_type='stock',
                  adjustment='native_unadjusted', max_seen_at=best, max_seen_kind=best_kind,
                  verified_through=verified_through_of(day, frequency, times),
                  data_fingerprint=rows_fingerprint(rows), row_count=len(rows),
                  status=quality.get('status') or 'unknown',
                  missing_times=json.dumps(quality.get('missing_times') or [], ensure_ascii=False),
                  stamp_json=json.dumps(stamp, ensure_ascii=False, sort_keys=True) if stamp is not None else None,
                  stamp_kind=stamp_kind, stamp_observed_at=stamp_observed,
                  row_sources=json.dumps(sources, ensure_ascii=False),
                  origin=(stamp or {}).get('origin') if isinstance(stamp, dict) else None,
                  legacy_lock=lock_payload, legacy_quality_observed=quality.get('observed_at'))
    expected = dict(code=code, frequency=frequency, rows=rows, quality=quality,
                    lock_payload=lock_payload, stamp=stamp)
    return record, expected, anomalies


def diff_partition(index, expected):
    """Compare index row against the freshly-read partition; return list of diffs."""
    code, frequency = expected['code'], expected['frequency']
    record = index.get(code, frequency)
    diffs = []
    if record is None:
        return [{'code': code, 'frequency': frequency, 'field': 'index_row', 'issue': 'missing'}]
    fingerprint = rows_fingerprint(expected['rows'])
    if record['data_fingerprint'] != fingerprint:
        diffs.append({'code': code, 'frequency': frequency, 'field': 'data_fingerprint',
                      'index': record['data_fingerprint'], 'actual': fingerprint})
    if record['row_count'] != len(expected['rows']):
        diffs.append({'code': code, 'frequency': frequency, 'field': 'row_count',
                      'index': record['row_count'], 'actual': len(expected['rows'])})
    if record['status'] != (expected['quality'].get('status') or 'unknown'):
        diffs.append({'code': code, 'frequency': frequency, 'field': 'status',
                      'index': record['status'], 'actual': expected['quality'].get('status')})
    actual_missing = json.dumps(expected['quality'].get('missing_times') or [], ensure_ascii=False)
    if record['missing_times'] != actual_missing:
        diffs.append({'code': code, 'frequency': frequency, 'field': 'missing_times',
                      'index': record['missing_times'], 'actual': actual_missing})
    if json.loads(record['stamp_json'] or 'null') != expected['stamp']:
        diffs.append({'code': code, 'frequency': frequency, 'field': 'stamp',
                      'index': record['stamp_json'], 'actual': expected['stamp']})
    # Watermark may legitimately advance past the shadow snapshot (live writes);
    # it must never regress below any legacy candidate.
    for value, kind in ((expected['lock_payload'], 'legacy_lock'),
                        (expected['quality'].get('observed_at'), 'legacy_quality')):
        parsed = _parse_iso(value)
        indexed = _parse_iso(record['max_seen_at'])
        if parsed and (indexed is None or indexed < parsed):
            diffs.append({'code': code, 'frequency': frequency, 'field': 'max_seen_at',
                          'issue': f'index behind {kind}', 'index': record['max_seen_at'], 'actual': value})
    through = verified_through_of(index.day, frequency, [r['time'] for r in expected['rows']])
    if record['verified_through'] != through:
        diffs.append({'code': code, 'frequency': frequency, 'field': 'verified_through',
                      'index': record['verified_through'], 'actual': through})
    return diffs


def enumerate_stems(store, day, limit=None):
    directory = store.root / f'date={day}'
    stems = sorted(p.name[:-len('.parquet')] for p in directory.glob('*.parquet'))
    return stems[:limit] if limit else stems


def run_parallel(items, fn, workers):
    """Ordered map that never hides a worker failure.

    list(pool.map(...)) raises before the pool joins its threads, so a single
    crash can leave snapshots still reading while the caller starts writing:
    the index then records a half-read partition and the next reconciliation
    reports a phantom difference. Drain the pool first, then re-raise.
    """
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = [pool.submit(fn, item) for item in items]
    try:
        pool.shutdown(wait=True)
    except Exception:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    results = []
    for item, future in zip(items, futures):
        error = future.exception()
        if error is not None:
            raise RuntimeError(f'分区处理失败: {item}: {error!r}') from error
        results.append(future.result())
    return results


def cmd_survey(args, store, day):
    directory = store.root / f'date={day}'
    counts = {'parquet': 0, 'lock': 0, 'import.json': 0}
    logical = {'parquet': 0, 'lock': 0, 'import.json': 0}
    blocks = {'parquet': 0, 'lock': 0, 'import.json': 0}
    for path in directory.iterdir():
        for suffix in counts:
            if path.name.endswith('.' + suffix):
                st = path.stat()
                counts[suffix] += 1
                logical[suffix] += st.st_size
                blocks[suffix] += st.st_blocks * 512
    report = dict(day=day, generated_at=datetime.now(SH).isoformat(),
                  counts=counts, logical_bytes=logical, disk_bytes=blocks,
                  sidecar_disk_total=blocks['lock'] + blocks['import.json'])
    _log(json.dumps(report, ensure_ascii=False))
    (_report_dir(store, day) / 'survey.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))


# A single-writer store republishes the whole Parquet file on every batch, so
# mtime/inode change under us. Retry a partition whose file moved mid-read
# instead of importing a half-written snapshot into the index.
SNAPSHOT_ATTEMPTS = 4


def stable_snapshot(store, day, stem):
    code, frequency = stem.rsplit('-', 1)
    path = store._path(code, day, frequency)
    last_error = None
    for _ in range(SNAPSHOT_ATTEMPTS):
        try:
            stat_before = path.stat()
        except FileNotFoundError:
            raise
        record, expected, anomalies = partition_snapshot(store, day, stem)
        try:
            stat_after = path.stat()
        except FileNotFoundError:
            last_error = 'partition disappeared mid-read'
            continue
        if (stat_before.st_mtime_ns, stat_before.st_ino) == (stat_after.st_mtime_ns, stat_after.st_ino):
            return record, expected, anomalies
        last_error = (f'partition changed mid-read '
                      f'(mtime {stat_before.st_mtime_ns} -> {stat_after.st_mtime_ns})')
    raise RuntimeError(f'快照不稳定: {stem} {last_error}')


def cmd_shadow(args, store, day):
    index = PartitionIndex(store.root, day)
    if index.switched():
        raise SystemExit('该日已切换；shadow 只在切换前运行（回滚后可重建）')
    index.initialize(switched=False)
    stems = enumerate_stems(store, day, args.limit)
    _log(f'影子导入 {len(stems)} 个分区 workers={args.workers}')
    started = time.monotonic()
    results = run_parallel(stems, lambda s: stable_snapshot(store, day, s), args.workers)
    records, anomalies, diffs = [], [], []
    for record, expected, found in results:
        records.append(record)
        anomalies.extend(found)
    index.bulk_load(records, anomalies)
    # Re-read from the index and diff against the same snapshot (catches load bugs).
    for record, expected, _ in results:
        diffs.extend(diff_partition(index, expected))
    report = dict(day=day, phase='shadow', partitions=len(stems), anomalies=len(anomalies),
                  diffs=diffs, elapsed_s=round(time.monotonic() - started, 2),
                  generated_at=datetime.now(SH).isoformat())
    (_report_dir(store, day) / 'shadow.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))
    _log(f'影子完成: {len(stems)} 分区, {len(anomalies)} 异常, {len(diffs)} 差异, {report["elapsed_s"]}s')
    if diffs:
        raise SystemExit('影子对账存在差异，禁止切换；见 shadow.json')


def cmd_cutover(args, store, day):
    index = PartitionIndex(store.root, day)
    if not index.path.is_file():
        raise SystemExit('先运行 shadow 建立索引')
    stems = enumerate_stems(store, day, args.limit)
    _log(f'切换前对账 {len(stems)} 个分区')
    results = run_parallel(stems, lambda s: stable_snapshot(store, day, s), args.workers)
    diffs, anomalies = [], []
    for record, expected, found in results:
        anomalies.extend(found)
        diffs.extend(diff_partition(index, expected))
    if diffs:
        (_report_dir(store, day) / 'cutover-diffs.json').write_text(json.dumps(diffs, ensure_ascii=False, indent=1))
        raise SystemExit(f'切换前对账有 {len(diffs)} 条差异，中止；见 cutover-diffs.json')
    # Fold last increments: re-snapshot under each partition flock and refresh
    # the index row before flipping the switch (writers keep using legacy
    # sidecars until switched=1; the flock serializes us against them).
    refreshed = 0
    for stem in stems:
        code, frequency = stem.rsplit('-', 1)
        path = store._path(code, day, frequency)
        with _write_lock(path.with_suffix('.lock')):
            record, expected, found = partition_snapshot(store, day, stem)
            anomalies.extend(found)
            current = index.get(code, frequency)
            if current is None or current['data_fingerprint'] != record['data_fingerprint'] \
               or (record['max_seen_at'] and (not current['max_seen_at'] or
                    record['max_seen_at'] > current['max_seen_at'])):
                record['release_version'] = int((current or {}).get('release_version') or 0) + 1
                index.bulk_load([record], writer='migration.cutover')
                refreshed += 1
    index.set_switched(True)
    manifest = index.write_manifest(_report_dir(store, day))
    report = dict(day=day, phase='cutover', partitions=len(stems), refreshed=refreshed,
                  anomalies=len(anomalies), manifest=str(manifest),
                  generated_at=datetime.now(SH).isoformat())
    (_report_dir(store, day) / 'cutover.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))
    _log(f'切换完成: refreshed={refreshed}, manifest={manifest}')


def cmd_rollback(args, store, day):
    index = PartitionIndex(store.root, day)
    if not index.path.is_file():
        raise SystemExit('没有索引可回滚')
    started = time.monotonic()
    synced = index.sync_to_legacy(store.root)
    index.set_switched(False)
    report = dict(day=day, phase='rollback', synced_partitions=len(synced),
                  elapsed_s=round(time.monotonic() - started, 2),
                  generated_at=datetime.now(SH).isoformat(),
                  note='水位只前进不回退；凭据按索引原文写回 .import.json')
    (_report_dir(store, day) / 'rollback.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))
    _log(f'回滚完成: {len(synced)} 分区同步回旧布局, {report["elapsed_s"]}s')


def cmd_verify(args, store, day):
    index = PartitionIndex(store.root, day)
    stems = enumerate_stems(store, day, args.limit)
    results = run_parallel(stems, lambda s: partition_snapshot(store, day, s), args.workers)
    diffs = []
    for _record, expected, _found in results:
        diffs.extend(diff_partition(index, expected))
    report = dict(day=day, phase='verify', partitions=len(stems), diffs=diffs,
                  generated_at=datetime.now(SH).isoformat())
    (_report_dir(store, day) / 'verify.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))
    _log(f'核验: {len(stems)} 分区, {len(diffs)} 差异')
    if diffs:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['survey', 'shadow', 'cutover', 'rollback', 'verify'])
    parser.add_argument('--day', required=True)
    parser.add_argument('--root', type=Path, default=None)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--limit', type=int, default=None)
    args = parser.parse_args()
    day = check_day(args.day)
    store = ParquetStore(args.root)
    {'survey': cmd_survey, 'shadow': cmd_shadow, 'cutover': cmd_cutover,
     'rollback': cmd_rollback, 'verify': cmd_verify}[args.command](args, store, day)


if __name__ == '__main__':
    main()