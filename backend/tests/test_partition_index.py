"""Stage-1 pilot contract: transactional watermark/receipt index for one day.

Covers the acceptance matrix: late-correction fencing before/after cutover and
after rollback, two distinct watermarks, archive_mtime evidence grading,
idempotent re-import, crash recovery at three interruption points, and
watermark-forward-only rollback.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3

import pytest

from app.chart_feed.models import BarBatch
from app.chart_feed.partition_index import (PartitionIndex, classify_stamp, market_of,
                                            rows_fingerprint, verified_through_of)
from app.chart_feed.store import ParquetStore, _read_file, _write_lock
from app.services.data_evidence import SH

CODE = '600658'
DAY = '2026-12-10'
FREQ = '5m'


def row(hm, price=10.0, *, code=CODE, day=DAY, freq=FREQ, source='test'):
    return dict(code=code, date=day, time=f'{day} {hm}:00', frequency=freq, source=source,
                open=price, high=price, low=price, close=price, previous_close=9.8,
                volume_lots=1.0, amount_yuan=1000.0)


def batch(rows, observed, *, code=CODE, freq=FREQ):
    return BarBatch(code, freq, rows, dict(observed_at=observed, warnings=[]))


def at(hm, second=0):
    return f'{DAY}T{hm}:{second:02d}+08:00'


def enable_index(root, day=DAY):
    index = PartitionIndex(root, day)
    index.initialize(switched=True)
    return index


def test_market_mapping():
    assert market_of('600658') == 'SH'
    assert market_of('000001') == 'SZ'
    assert market_of('920001') == 'BJ'
    assert market_of('430047') == 'BJ'


def test_stamp_evidence_grading():
    observed, kind = classify_stamp(dict(origin='netdisk_zip', revision=at('00:08')))
    assert kind == 'archive_mtime' and observed == at('00:08')
    observed, kind = classify_stamp(dict(origin='pg_evidence', fetched_at=at('15:40')))
    assert kind == 'receipt' and observed == at('15:40')
    assert classify_stamp(dict(origin='netdisk_zip')) == (None, 'missing')
    assert classify_stamp(None) == (None, 'missing')


def test_two_watermarks_are_distinct(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    # 15:00 print exists but 10:30 has a hole: max_seen advances, verified_through stops.
    rows = [row('09:35'), row('09:40'), row('09:45'), row('09:50'), row('09:55'),
            row('10:00'), row('15:00')]
    store.upsert(batch(rows, at('15:01')))
    record = index.get(CODE, FREQ)
    assert record['max_seen_at'] == at('15:01')
    assert record['verified_through'] == DAY + ' 10:00:00'
    assert '10:30' in json.loads(record['missing_times'])
    # Filling the hole advances verified_through to the end of the grid.
    store.upsert(batch([row(hm) for hm in ('10:30', '11:00', '11:30', '13:05', '13:30',
                                          '14:00', '14:30', '14:55', '09:40', '09:45', '09:50',
                                          '09:55', '10:05', '10:10', '10:15', '10:20', '10:25',
                                          '10:35', '10:40', '10:45', '10:50', '10:55', '11:05',
                                          '11:10', '11:15', '11:20', '11:25', '13:10', '13:15',
                                          '13:20', '13:25', '13:35', '13:40', '13:45', '13:50',
                                          '13:55', '14:05', '14:10', '14:15', '14:20', '14:25',
                                          '14:35', '14:40', '14:45', '14:50')], at('15:02')))
    record = index.get(CODE, FREQ)
    assert record['verified_through'] == DAY + ' 15:00:00'
    assert record['max_seen_at'] == at('15:02')


def late_correction_scenario(store):
    """10:00 quote -> 10:02 same-price newer observation -> late 10:01 conflict."""
    store.upsert(batch([row('10:00', 10.0)], at('10:00', 30)))
    store.upsert(batch([row('10:00', 10.0)], at('10:02', 0)))
    changed = store.upsert(batch([row('10:00', 9.0)], at('10:01', 0)))
    rows, quality = _read_file(store._path(CODE, DAY, FREQ))
    assert changed == 0
    assert rows[0]['close'] == 10.0
    return rows, quality


def test_late_correction_fenced_before_cutover(tmp_path):
    store = ParquetStore(tmp_path)
    late_correction_scenario(store)
    lock = store._path(CODE, DAY, FREQ).with_suffix('.lock')
    assert lock.read_text() == at('10:02')


def test_late_correction_fenced_after_cutover(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    late_correction_scenario(store)
    record = index.get(CODE, FREQ)
    assert record['max_seen_at'] == at('10:02')
    # Legacy lock payload is no longer the owner on a migrated day.
    assert store._path(CODE, DAY, FREQ).with_suffix('.lock').read_bytes() == b''
    assert index.revisions(CODE, FREQ)[-1]['release_version'] >= 1


def test_late_correction_fenced_after_rollback(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    late_correction_scenario(store)
    synced = index.sync_to_legacy(tmp_path)
    assert (CODE, FREQ) in synced
    index.set_switched(False)
    lock = store._path(CODE, DAY, FREQ).with_suffix('.lock')
    assert lock.read_text() == at('10:02')
    # After rollback the legacy path must still fence the late 10:01 conflict.
    changed = store.upsert(batch([row('10:00', 9.0)], at('10:01')))
    rows, _ = _read_file(store._path(CODE, DAY, FREQ))
    assert changed == 0 and rows[0]['close'] == 10.0


def test_rollback_never_regresses_watermark(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    store.upsert(batch([row('10:00')], at('10:02')))
    # A legacy writer (not migrated) advanced the old lock even further.
    lock = store._path(CODE, DAY, FREQ).with_suffix('.lock')
    lock.write_text(at('11:00'))
    index.sync_to_legacy(tmp_path)
    assert lock.read_text() == at('11:00')


def test_import_receipt_roundtrip_and_idempotence(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'import_minute_warehouse',
        Path(__file__).resolve().parents[2] / 'scripts' / 'import_minute_warehouse.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    # Source stamp carries ONLY the archive fingerprint. The importer must add
    # the real landing clock itself: today's import time is not a historical
    # receipt (import_time), and first_received stays unknown.
    source = dict(origin='netdisk_zip', revision='2026-12-11T00:08:00+08:00')
    rows = [row('09:35'), row('09:40')]
    before = datetime.now(SH)
    assert module.import_partition(store, CODE, DAY, FREQ, rows, source) == 'imported'
    after = datetime.now(SH)
    # Same source fingerprint re-run is skipped even though observed_at differs.
    assert module.import_partition(store, CODE, DAY, FREQ, rows, source) == 'skipped'
    record = index.get(CODE, FREQ)
    stamp = json.loads(record['stamp_json'])
    assert stamp['origin'] == 'netdisk_zip'
    assert stamp['revision'] == '2026-12-11T00:08:00+08:00'
    assert stamp['observed_kind'] == 'import_time'
    assert stamp['first_received'] == 'unknown'
    landed = datetime.fromisoformat(stamp['observed_at'])
    assert before <= landed <= after
    # Landing time is a true observation clock for fencing, graded import_time.
    assert record['stamp_kind'] == 'import_time'
    assert record['stamp_observed_at'] == stamp['observed_at']
    assert record['max_seen_at'] == stamp['observed_at']
    assert record['max_seen_kind'] == 'import_time'
    revision = index.revisions(CODE, FREQ)[-1]
    assert revision['observed_kind'] == 'import_time'
    assert revision['observed_at'] == stamp['observed_at']
    # Same package re-run produces zero effective bar changes.
    rows_before, _ = _read_file(store._path(CODE, DAY, FREQ))
    changed = store.upsert(batch(rows, stamp['observed_at']))
    rows_after, _ = _read_file(store._path(CODE, DAY, FREQ))
    assert changed == 0 and rows_before == rows_after
    # Rollback restores the receipt verbatim to the legacy sidecar.
    index.sync_to_legacy(tmp_path)
    legacy = json.loads(store._path(CODE, DAY, FREQ).with_suffix('.import.json').read_text())
    assert legacy == stamp


def test_pg_evidence_import_keeps_real_receipt_grade(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'import_minute_warehouse',
        Path(__file__).resolve().parents[2] / 'scripts' / 'import_minute_warehouse.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    fetched = '2026-12-10T15:40:00+08:00'
    stamp = dict(origin='pg_evidence', fetched_at=fetched, observed_at=fetched)
    rows = [row('09:35'), row('09:40')]
    assert module.import_partition(store, CODE, DAY, FREQ, rows, stamp) == 'imported'
    assert module.import_partition(store, CODE, DAY, FREQ, rows, stamp) == 'skipped'
    record = index.get(CODE, FREQ)
    assert json.loads(record['stamp_json']) == stamp
    assert record['stamp_kind'] == 'receipt'
    assert record['max_seen_at'] == fetched
    assert index.revisions(CODE, FREQ)[-1]['observed_kind'] == 'receipt'


def test_import_time_never_satisfies_strict_chart(tmp_path):
    """P0-2: a warehouse import landing today can never prove a historical
    decision instant saw the bars, no matter how late asof is."""
    import importlib.util
    from app.datahub.parquet_query import minute_range
    from app.services.strict_replay import StrictReplayError, visibility
    spec = importlib.util.spec_from_file_location(
        'import_minute_warehouse',
        Path(__file__).resolve().parents[2] / 'scripts' / 'import_minute_warehouse.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    source = dict(origin='netdisk_zip', revision='2026-12-11T00:08:00+08:00')
    rows = [row('09:35'), row('09:40')]
    assert module.import_partition(store, CODE, DAY, FREQ, rows, source) == 'imported'
    record = index.get(CODE, FREQ)
    stamp = json.loads(record['stamp_json'])
    landed = stamp['observed_at']
    # Strict at the historical decision instant AND far in the future: refused.
    for asof in (f'{DAY}T10:00:00+08:00', '2027-01-01T00:00:00+08:00'):
        with pytest.raises(StrictReplayError) as exc:
            minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path,
                         asof=asof, strict=True)
        assert exc.value.rejected[0]['kind'] == 'import_time'
        assert '证据不足:import_time' in exc.value.rejected[0]['reason']
    # Post-hoc research still reads the final archive, honestly labelled.
    latest = minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path)
    assert len(latest) == 2
    v = visibility(dict(code=CODE, business_time=f'{DAY}T09:35:00+08:00',
                        first_available_at=landed, origin='netdisk_zip',
                        evidence_kind='import_time'), '2027-01-01T00:00:00+08:00',
                   interval_minutes=5)
    assert v['visible'] is False and v['reason'] == '证据不足:import_time'


def test_changed_zip_revision_reimports_with_new_landing_time(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'import_minute_warehouse',
        Path(__file__).resolve().parents[2] / 'scripts' / 'import_minute_warehouse.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    rows = [row('09:35'), row('09:40')]
    first = dict(origin='netdisk_zip', revision='2026-12-11T00:08:00+08:00')
    assert module.import_partition(store, CODE, DAY, FREQ, rows, first) == 'imported'
    stamp1 = json.loads(index.get(CODE, FREQ)['stamp_json'])
    # A genuinely newer archive revision re-imports; landing clock moves forward.
    second = dict(origin='netdisk_zip', revision='2026-12-12T00:08:00+08:00')
    corrected = [row('09:35', 10.5), row('09:40')]
    assert module.import_partition(store, CODE, DAY, FREQ, corrected, second) == 'imported'
    stamp2 = json.loads(index.get(CODE, FREQ)['stamp_json'])
    assert stamp2['revision'] == second['revision']
    assert stamp2['observed_at'] >= stamp1['observed_at']
    assert stamp2['observed_kind'] == 'import_time'
    assert store.read_frequency(CODE, DAY, FREQ)[0]['close'] == 10.5
    # And the corrected source is idempotent again.
    assert module.import_partition(store, CODE, DAY, FREQ, corrected, second) == 'skipped'


def test_missing_receipt_time_stays_missing(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    store.upsert(batch([row('09:35')], at('15:40')))
    index.save_stamp(CODE, FREQ, dict(origin='netdisk_zip'))
    record = index.get(CODE, FREQ)
    assert record['stamp_kind'] == 'missing' and record['stamp_observed_at'] is None


def test_corrupt_legacy_timestamp_is_quarantined_not_dropped(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    store.upsert(batch([row('09:35')], at('10:02')))
    lock = store._path(CODE, DAY, FREQ).with_suffix('.lock')
    lock.write_bytes(b'\xff\xfe not-a-timestamp')
    seen, kind = index.effective_watermark(CODE, FREQ, lock.read_bytes().decode('ascii', errors='replace'),
                                           at('10:02'))
    assert seen == at('10:02')
    assert any(a['kind'] == 'corrupt_timestamp' for a in index.anomalies())
    # The store still works with a corrupt legacy payload on a migrated day.
    assert store.upsert(batch([row('09:40')], at('10:05'))) >= 0


def test_crash_after_publish_before_index_commit_recovers(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    store.upsert(batch([row('09:35')], at('10:00')))
    version = index.get(CODE, FREQ)['release_version']
    # Simulate: data file published, process died before the index transaction.
    rows, quality = _read_file(store._path(CODE, DAY, FREQ))
    rows.append(row('09:40'))
    from app.chart_feed.store import _replace
    _replace(store._path(CODE, DAY, FREQ), rows, quality)
    assert index.get(CODE, FREQ)['release_version'] == version  # index trails
    # Next write reconciles first, readers only ever saw complete files.
    store.upsert(batch([row('09:45')], at('10:05')))
    record = index.get(CODE, FREQ)
    assert record['release_version'] >= version + 2
    writers = [r['writer'] for r in index.revisions(CODE, FREQ)]
    assert 'reconcile' in writers
    assert record['row_count'] == 3


def test_crash_mid_temp_write_leaves_no_partial_file(tmp_path):
    store = ParquetStore(tmp_path)
    enable_index(tmp_path)
    store.upsert(batch([row('09:35')], at('10:00')))
    directory = store._path(CODE, DAY, FREQ).parent
    # A torn temporary file from a killed writer must never be read as data.
    (directory / '.bars-torn.parquet').write_bytes(b'PAR1-torn')
    rows, _ = _read_file(store._path(CODE, DAY, FREQ))
    assert len(rows) == 1
    assert store.upsert(batch([row('09:40')], at('10:05'))) == 1


def test_crash_after_commit_before_task_returns_resumes(tmp_path):
    """Interruption point 3: data published AND index committed, but the calling
    task died before recording completion. Restart: readers see the complete
    version, the same batch resumes with zero changes, gap ledger survives."""
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    store.upsert(batch([row('09:35'), row('15:00')], at('15:01')))
    record = index.get(CODE, FREQ)
    assert record['release_version'] == 1
    assert '10:30' in json.loads(record['missing_times'])
    # "Restart": fresh store/index handles, same batch re-delivered.
    store2 = ParquetStore(tmp_path)
    index2 = PartitionIndex.enabled_for(tmp_path, DAY)
    assert index2 is not None
    changed = store2.upsert(batch([row('09:35'), row('15:00')], at('15:01')))
    assert changed == 0
    after = index2.get(CODE, FREQ)
    assert after['missing_times'] == record['missing_times']
    assert after['data_fingerprint'] == record['data_fingerprint']
    rows, _ = _read_file(store2._path(CODE, DAY, FREQ))
    assert len(rows) == 2


def test_manifest_exports_from_committed_index_only(tmp_path):
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path)
    store.upsert(batch([row('09:35')], at('10:00')))
    target = index.write_manifest(tmp_path / 'reports')
    manifest = json.loads(target.read_text())
    assert manifest['partitions'] == 1
    entry = manifest['entries'][0]
    assert entry['code'] == CODE and entry['max_seen_at'] == at('10:00')
    assert entry['release_version'] == 1 and entry['data_fingerprint']


def test_unmigrated_day_keeps_legacy_behaviour(tmp_path):
    store = ParquetStore(tmp_path)
    # Index exists but not switched -> legacy sidecars remain authoritative.
    index = PartitionIndex(tmp_path, DAY)
    index.initialize(switched=False)
    late_correction_scenario(store)
    lock = store._path(CODE, DAY, FREQ).with_suffix('.lock')
    assert lock.read_text() == at('10:02')
    assert index.get(CODE, FREQ) is None


def test_enabled_for_requires_switch_flag(tmp_path):
    assert PartitionIndex.enabled_for(tmp_path, DAY) is None
    index = PartitionIndex(tmp_path, DAY)
    index.initialize(switched=False)
    assert PartitionIndex.enabled_for(tmp_path, DAY) is None
    index.set_switched(True)
    assert PartitionIndex.enabled_for(tmp_path, DAY) is not None


def test_verified_through_grid_prefix():
    assert verified_through_of(DAY, FREQ, []) is None
    assert verified_through_of(DAY, FREQ, [DAY + ' 09:35:00']) == DAY + ' 09:35:00'
    assert verified_through_of(DAY, '1d', [DAY + ' 15:00:00']) == DAY + ' 15:00:00'
    times = [DAY + ' 10:30:00', DAY + ' 11:30:00', DAY + ' 15:00:00']
    assert verified_through_of(DAY, '60m', times) == DAY + ' 11:30:00'  # stops before the 14:00 hole

@pytest.mark.parametrize('indexed', [False, True])
async def test_zip_and_pg_publish_once_and_cannot_claim_each_other(tmp_path, monkeypatch, indexed):
    import importlib.util
    from app.datahub.parquet_query import minute_range, _evidence
    from app.services.strict_replay import StrictReplayError

    spec = importlib.util.spec_from_file_location(
        'warehouse_both', Path(__file__).resolve().parents[2] / 'scripts' / 'import_minute_warehouse.py')
    imp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(imp)
    store = ParquetStore(tmp_path)
    index = enable_index(tmp_path) if indexed else None
    path = store._path(CODE, DAY, FREQ)

    def bar(hm, price):
        return dict(t=f'{DAY} {hm}:00', o=price, h=price, l=price, c=price,
                    source_fetched_at=at('16:00'))

    archive = [bar('09:35', 10.)]
    receipts = {'09:35': bar('09:35', 99.), '09:40': bar('09:40', 12.)}

    async def local_pg(*args):
        return {DAY: (receipts, at('15:40'))}

    monkeypatch.setattr(imp.local_zip, 'read_bars', lambda *args: archive)
    monkeypatch.setattr(imp, 'pg_evidence_days', local_pg)

    async def run(**kw):
        return await imp.import_symbol(CODE, [DAY], [FREQ], store, today='2026-12-11', **kw)

    assert await run(dry_run=True) == {'imported': 1}
    assert not path.exists()
    assert await run() == {'imported': 1}
    first = imp._source_stamp(store, CODE, DAY, FREQ)
    assert first['supplemental_times'] == [f'{DAY} 09:40:00']
    assert [r['close'] for r in store.read_frequency(CODE, DAY, FREQ)] == [10., 12.]
    before = path.stat()
    assert await run() == {'skipped': 1}
    assert imp._source_stamp(store, CODE, DAY, FREQ) == first
    assert path.stat().st_ino == before.st_ino
    if index:
        assert len(index.revisions(CODE, FREQ)) == 1
        assert not path.with_suffix('.import.json').exists()
    # Even if the ZIP mount then disappears a stale PG batch cannot claim it.
    archive.clear()
    assert await run() == {'skipped': 1}
    assert imp._source_stamp(store, CODE, DAY, FREQ) == first
    assert _evidence(path)[1] == 'import_time'
    for cutoff in (at('10:00'), '2028-01-01T00:00:00+08:00'):
        with pytest.raises(StrictReplayError):
            minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path, strict=True, asof=cutoff)
    # Late PG holes remain non-tradable even when added to an older publication.
    receipts['09:45'] = bar('09:45', 13.)
    assert await run() == {'imported': 1}
    assert len(store.read_frequency(CODE, DAY, FREQ)) == 3
    assert _evidence(path)[1] == 'import_time'
    assert await run() == {'skipped': 1}
