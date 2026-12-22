"""Strict chart evidence stays bound to the published file across cutovers."""
import json
import sqlite3

import pytest

from app.chart_feed.models import BarBatch
from app.chart_feed.partition_index import PartitionIndex, classify_stamp
from app.chart_feed.store import ParquetStore, _read_file, _replace
from app.datahub.parquet_query import minute_range
from app.services.strict_replay import StrictReplayError

DAY, CODE, FREQ = '2026-12-10', '600658', '5m'
EARLY, LATE = (f'{DAY}T{hm}:00+08:00' for hm in ('09:36', '10:36'))
PG = dict(origin='pg_evidence', fetched_at=EARLY, observed_at=EARLY)
ZIP = dict(origin='netdisk_zip', revision=EARLY, observed_at=EARLY)


def publish(root, *, observed=EARLY, source='kline_history', grade=None):
    store = ParquetStore(root)
    row = dict(code=CODE, date=DAY, frequency=FREQ, time=f'{DAY} 09:35:00',
               source=source, open=10, high=10, low=10, close=10)
    quality = dict(observed_at=observed, warnings=[])
    if grade:
        quality['observed_kind'] = grade
    store.upsert(BarBatch(CODE, FREQ, [row], quality))
    return store._path(CODE, DAY, FREQ)


def strict(root, asof=LATE, **kw):
    return minute_range(CODE, DAY, DAY, root=root, frequency=FREQ, strict=True, asof=asof, **kw)


def test_cutover_uses_active_stamp_then_rollback_uses_sidecar(tmp_path, monkeypatch):
    idx = PartitionIndex(tmp_path, DAY)
    idx.initialize(switched=True)
    target = publish(tmp_path)
    idx.save_stamp(CODE, FREQ, ZIP)
    target.with_suffix('.import.json').write_text(json.dumps(PG))
    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        def only_read(database, **kwargs):
            assert kwargs['uri'] and database.endswith('?mode=ro')
            return connect(database, **kwargs)
        patch.setattr(sqlite3, 'connect', only_read)
        with pytest.raises(StrictReplayError, match='archive_mtime'):
            strict(tmp_path)
    idx.set_switched(False)
    assert len(strict(tmp_path)) == 1


@pytest.mark.parametrize('origin', ['netdisk_zip', 'local_zip', 'local_unadjusted_zip'])
def test_archive_cannot_declare_receipt(tmp_path, origin):
    target = publish(tmp_path, grade='receipt')
    stamp = dict(ZIP, origin=origin, observed_kind='receipt', fetched_at=EARLY)
    assert classify_stamp(stamp)[1] == 'archive_mtime'
    target.with_suffix('.import.json').write_text(json.dumps(stamp))
    with pytest.raises(StrictReplayError, match='archive_mtime'):
        strict(tmp_path)


def test_ungraded_legacy_zip_rows_do_not_inherit_pg_stamp(tmp_path):
    target = publish(tmp_path, source='本地归档原生5分钟')
    for stamp in (None, PG):
        if stamp:
            target.with_suffix('.import.json').write_text(json.dumps(stamp))
        with pytest.raises(StrictReplayError, match='archive_mtime'):
            strict(tmp_path)


def test_weakest_grade_wins_and_receipt_cannot_backdate_footer(tmp_path):
    target = publish(tmp_path, observed=LATE, grade='receipt')
    target.with_suffix('.import.json').write_text(json.dumps(PG))
    with pytest.raises(StrictReplayError, match='较晚修订'):
        strict(tmp_path, EARLY)
    with target.open('rb') as stream:
        assert len(strict(tmp_path, opened=stream)) == 1
        rows, quality = _read_file(target)
        _replace(target, rows, dict(quality, observed_kind='import_time'))
        with pytest.raises(StrictReplayError, match='missing'):
            strict(tmp_path, opened=stream)
    with pytest.raises(StrictReplayError, match='import_time'):
        strict(tmp_path)


@pytest.mark.parametrize('raw', ['{', 'null', '[]', '{}', '{"origin":"pg_evidence"}'])
def test_damaged_sidecar_cannot_fall_back_to_collector_clock(tmp_path, raw):
    target = publish(tmp_path)
    target.with_suffix('.import.json').write_text(raw)
    with pytest.raises(StrictReplayError, match='missing'):
        strict(tmp_path)
    assert len(minute_range(CODE, DAY, DAY, root=tmp_path, frequency=FREQ)) == 1


@pytest.mark.parametrize('damage', ['stamp_json', 'stamp_kind', 'data_fingerprint', 'no_row', 'db'])
def test_damaged_active_index_cannot_fall_back_to_legacy(tmp_path, damage):
    idx = PartitionIndex(tmp_path, DAY)
    idx.initialize(switched=True)
    target = publish(tmp_path)
    idx.save_stamp(CODE, FREQ, PG)
    target.with_suffix('.import.json').write_text(json.dumps(PG))
    assert len(strict(tmp_path)) == 1
    if damage == 'db':
        idx.path.write_bytes(b'invalid sqlite')
    else:
        with idx._conn() as conn:
            if damage == 'no_row':
                conn.execute('DELETE FROM partitions')
            else:
                conn.execute(f"UPDATE partitions SET {damage} = 'broken'")
    with pytest.raises(StrictReplayError, match='missing'):
        strict(tmp_path)
