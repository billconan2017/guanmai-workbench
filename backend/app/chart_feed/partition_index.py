"""Transactional per-day index of partition watermarks and import receipts.

The legacy layout keeps two sidecars per partition: ``<stem>.lock`` (flock file
whose payload is the max observation watermark) and ``<stem>.import.json``
(the importer's source-fingerprint stamp). For an enabled pilot day both move
into one SQLite file under the warehouse root:

    <root>/_index/date=YYYY-MM-DD.sqlite

Design rules (stage-1 migration contract):

* The per-partition ``.lock`` file stays the flock mutex in BOTH layouts, so
  old and new writers serialize on the same inode. Only the watermark payload
  and the import stamp change owner.
* Two distinct watermarks are recorded:
    - ``max_seen_at``      fences late corrections (max of legacy lock payload,
      legacy quality.observed_at, import stamp observation and the effective
      observation times actually present in the Parquet rows);
    - ``verified_through`` only advances across a gap-free prefix of the
      session grid ("continuous verification"); a 15:00 print never pulls it
      past a 10:30 hole.
* Import receipts are stored verbatim (``stamp_json``). ZIP-derived
  observations are labelled ``archive_mtime``; a missing trusted receipt time
  stays missing (``observed_kind='missing'``), never invented.
* Every committed data publication appends an immutable revision row
  (fingerprint + release version), so overwrite history survives even though
  the Parquet file itself only keeps the newest revision.
* Writers that are not migrated keep working on the legacy sidecars; the
  index reconciles their watermark forward (max) on the next indexed write.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from app.services.data_evidence import SH

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS partitions(
  code TEXT NOT NULL,
  day TEXT NOT NULL,
  frequency TEXT NOT NULL,
  market TEXT NOT NULL,
  asset_type TEXT NOT NULL,
  adjustment TEXT NOT NULL,
  max_seen_at TEXT,
  max_seen_kind TEXT NOT NULL DEFAULT 'missing',
  verified_through TEXT,
  data_fingerprint TEXT,
  release_version INTEGER NOT NULL DEFAULT 0,
  row_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'unknown',
  missing_times TEXT NOT NULL DEFAULT '[]',
  stamp_json TEXT,
  stamp_kind TEXT NOT NULL DEFAULT 'missing',
  stamp_observed_at TEXT,
  row_sources TEXT NOT NULL DEFAULT '[]',
  conflict TEXT,
  legacy_lock TEXT,
  legacy_quality_observed TEXT,
  migrated_at TEXT,
  updated_at TEXT,
  PRIMARY KEY(code, day, frequency));
CREATE TABLE IF NOT EXISTS revisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL, day TEXT NOT NULL, frequency TEXT NOT NULL,
  release_version INTEGER NOT NULL,
  data_fingerprint TEXT NOT NULL,
  observed_at TEXT, observed_kind TEXT NOT NULL,
  origin TEXT, stamp_json TEXT,
  rows_changed INTEGER NOT NULL DEFAULT 0,
  writer TEXT,
  created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS revisions_part ON revisions(code, day, frequency, id);
CREATE TABLE IF NOT EXISTS anomalies(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL, day TEXT NOT NULL, frequency TEXT NOT NULL,
  kind TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def market_of(code):
    if code.startswith(('4', '8', '92')):
        return 'BJ'
    if code.startswith(('5', '6', '9')):
        return 'SH'
    return 'SZ'


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


def _parse(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else None


ZIP_ORIGINS = ('netdisk_zip', 'local_unadjusted_zip', 'local_zip')


def classify_stamp(stamp):
    """(observed_at, kind) for an import receipt, preserving evidence grade.

    netdisk_zip revisions are the archive member mtime, not a trusted receipt
    time -> 'archive_mtime'. pg_evidence fetched_at is a real receive time.
    Anything else keeps its own label; missing stays missing.

    A landing time fences writes, but no explicit grade can turn a ZIP into
    a trusted historical receipt. PG receipts require the source fetched_at.
    """
    if not isinstance(stamp, dict):
        return None, 'missing'
    origin = stamp.get('origin')
    explicit = stamp.get('observed_kind')
    observed = stamp.get('observed_at')
    if explicit == 'import_time':
        return (observed, explicit) if _parse(observed) else (None, 'missing')
    if explicit not in (None, 'receipt', 'archive_mtime'):
        return None, 'missing'
    if origin in ZIP_ORIGINS or explicit == 'archive_mtime':
        revision = stamp.get('revision') or observed
        return (revision, 'archive_mtime') if _parse(revision) else (None, 'missing')
    if origin == 'pg_evidence':
        fetched = stamp.get('fetched_at')
        return (fetched, 'receipt') if _parse(fetched) else (None, 'missing')
    return observed, 'declared' if observed else 'missing'


def rows_fingerprint(rows):
    """Order-insensitive content hash over the stored schema columns."""
    from .store import _SCHEMA
    names = _SCHEMA.names
    payload = sorted(json.dumps([r.get(k) for k in names], ensure_ascii=False,
                                sort_keys=True, default=str) for r in rows)
    return hashlib.sha256('\n'.join(payload).encode()).hexdigest()


def verified_through_of(day, frequency, times):
    """Last grid slot of the gap-free prefix; None when the opening print is absent."""
    from app.market_hours import time_grid
    from .validation import INTRADAY
    if frequency == '1d':
        return day + ' 15:00:00' if times else None
    if frequency not in INTRADAY:
        return max(times) if times else None
    grid = time_grid(INTRADAY[frequency])
    present = {t[11:16] for t in times}
    through = None
    for hm in grid:
        if hm not in present:
            break
        through = day + ' ' + hm + ':00'
    return through


class PartitionIndex:
    """SQLite index for one pilot day. One connection per operation; WAL mode."""

    def __init__(self, root, day):
        self.day = day
        self.path = Path(root) / '_index' / f'date={day}.sqlite'

    # -- lifecycle ---------------------------------------------------------
    @classmethod
    def enabled_for(cls, root, day):
        """A day is migrated when its index exists and is marked switched."""
        path = Path(root) / '_index' / f'date={day}.sqlite'
        if not path.is_file():
            return None
        try:
            with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)) as conn:
                row = conn.execute("SELECT value FROM meta WHERE key='switched'").fetchone()
        except sqlite3.Error:
            return None
        return cls(root, day) if row and row[0] == '1' else None

    def replay_record(self, code, frequency):
        """Read the switch and the active partition in the same read snapshot.

        Only an absent or explicitly inactive index delegates to legacy proof.
        A broken or incomplete active index must fail closed, without writing
        schema, hydrating missing receipts or recording anomalies on this path.
        """
        try:
            self.path.stat()
        except FileNotFoundError:
            return None
        uri = self.path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            meta = dict(conn.execute('SELECT key,value FROM meta'))
            if meta.get('day') != self.day or meta.get('switched') not in ('0', '1'):
                raise ValueError('分区索引缺少有效切换凭据')
            if meta['switched'] == '0':
                return None
            record = conn.execute('SELECT data_fingerprint,stamp_json,stamp_kind,stamp_observed_at '
                                  'FROM partitions WHERE code=? AND day=? AND frequency=?',
                                  (code, self.day, frequency)).fetchone()
            if record is None:
                raise ValueError('已切换的分区缺少索引记录')
            return dict(record)

    @contextmanager
    def _conn(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=FULL')
            conn.executescript(_SCHEMA)
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self, *, switched=False):
        with self._conn() as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
            conn.execute("INSERT OR REPLACE INTO meta VALUES('day',?)", (self.day,))
            conn.execute("INSERT OR REPLACE INTO meta VALUES('switched',?)", ('1' if switched else '0',))

    def set_switched(self, value):
        with self._conn() as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES('switched',?)", ('1' if value else '0',))

    def switched(self):
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='switched'").fetchone()
        return bool(row and row[0] == '1')

    # -- records -----------------------------------------------------------
    def get(self, code, frequency):
        with self._conn() as conn:
            row = conn.execute('SELECT * FROM partitions WHERE code=? AND day=? AND frequency=?',
                               (code, self.day, frequency)).fetchone()
        return dict(row) if row else None

    def all_partitions(self):
        with self._conn() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM partitions ORDER BY code, frequency')]

    def anomalies(self):
        with self._conn() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM anomalies ORDER BY id')]

    def revisions(self, code=None, frequency=None):
        sql = 'SELECT * FROM revisions WHERE day=?'
        args = [self.day]
        if code:
            sql += ' AND code=?'; args.append(code)
        if frequency:
            sql += ' AND frequency=?'; args.append(frequency)
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql + ' ORDER BY id', args)]

    def bulk_load(self, records, anomalies=(), writer='migration.shadow', refresh=False):
        """One-transaction shadow load. Each record is a full partitions row dict
        plus an initial revision; anomalies are (code,frequency,kind,detail).

        The shadow case is an initial load: never move a known partition
        backwards. refresh=True is for reconciliation (shadow re-run, cutover
        fold-in, rollback self-heal), where a re-read snapshot is the new truth
        and must replace a stale row.
        """
        now = datetime.now(SH).isoformat()
        with self._conn() as conn:
            for r in records:
                if not refresh and self._stale_against(conn, r):
                    continue
                conn.execute("""INSERT INTO partitions(code,day,frequency,market,asset_type,adjustment,
                                 max_seen_at,max_seen_kind,verified_through,data_fingerprint,release_version,
                                 row_count,status,missing_times,stamp_json,stamp_kind,stamp_observed_at,
                                 row_sources,legacy_lock,legacy_quality_observed,migrated_at,updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(code,day,frequency) DO UPDATE SET
                                 max_seen_at=excluded.max_seen_at, max_seen_kind=excluded.max_seen_kind,
                                 verified_through=excluded.verified_through,
                                 data_fingerprint=excluded.data_fingerprint,
                                 release_version=excluded.release_version, row_count=excluded.row_count,
                                 status=excluded.status, missing_times=excluded.missing_times,
                                 stamp_json=excluded.stamp_json, stamp_kind=excluded.stamp_kind,
                                 stamp_observed_at=excluded.stamp_observed_at, row_sources=excluded.row_sources,
                                 legacy_lock=excluded.legacy_lock,
                                 legacy_quality_observed=excluded.legacy_quality_observed,
                                 updated_at=excluded.updated_at""",
                             (r['code'], self.day, r['frequency'], r['market'], r['asset_type'],
                              r['adjustment'], r['max_seen_at'], r['max_seen_kind'], r['verified_through'],
                              r['data_fingerprint'], r.get('release_version', 1), r['row_count'], r['status'],
                              r['missing_times'], r.get('stamp_json'), r.get('stamp_kind', 'missing'),
                              r.get('stamp_observed_at'), r.get('row_sources', '[]'),
                              r.get('legacy_lock'), r.get('legacy_quality_observed'), now, now))
                conn.execute("""INSERT INTO revisions(code,day,frequency,release_version,data_fingerprint,
                                 observed_at,observed_kind,origin,stamp_json,rows_changed,writer,created_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                             (r['code'], self.day, r['frequency'], r.get('release_version', 1),
                              r['data_fingerprint'], r['max_seen_at'], r['max_seen_kind'],
                              r.get('origin'), r.get('stamp_json'), 0, writer, now))
            for code, frequency, kind, detail in anomalies:
                conn.execute("""INSERT INTO anomalies(code,day,frequency,kind,detail,created_at)
                               VALUES(?,?,?,?,?,?)""", (code, self.day, frequency, kind, detail, now))

    def add_anomaly(self, code, frequency, kind, detail):
        with self._conn() as conn:
            conn.execute('INSERT INTO anomalies(code,day,frequency,kind,detail,created_at) VALUES(?,?,?,?,?,?)',
                         (code, self.day, frequency, kind, detail, datetime.now(SH).isoformat()))

    # -- watermark transactions (callers hold the partition flock) ---------
    def effective_watermark(self, code, frequency, legacy_stamp=None, legacy_quality=None):
        """max(index, legacy lock payload, legacy quality, import receipt).

        Unparseable timestamps are quarantined as anomalies, never silently
        dropped: the remaining valid candidates still fence late data.
        """
        record = self.get(code, frequency) or {}
        candidates = [(record.get('max_seen_at'), record.get('max_seen_kind') or 'index')]
        for value, kind in ((legacy_stamp, 'legacy_lock'),
                            (legacy_quality, 'legacy_quality')):
            if value:
                candidates.append((value, kind))
        stamp = self.load_stamp(code, frequency)
        observed, kind = classify_stamp(stamp)
        if observed:
            candidates.append((observed, 'import_' + kind))
        best, best_kind, best_dt = None, 'missing', None
        for value, kind in candidates:
            parsed = _parse(value)
            if parsed is None:
                self.add_anomaly(code, frequency, 'corrupt_timestamp',
                                 json.dumps({'kind': kind, 'value': value}, ensure_ascii=False))
                continue
            if best_dt is None or parsed > best_dt:
                best, best_kind, best_dt = value, kind, parsed
        return best, best_kind

    def load_stamp(self, code, frequency):
        record = self.get(code, frequency)
        if record and record.get('stamp_json'):
            try:
                return json.loads(record['stamp_json'])
            except ValueError:
                self.add_anomaly(code, frequency, 'corrupt_stamp', record['stamp_json'][:500])
        return None

    def save_stamp(self, code, frequency, stamp):
        observed, kind = classify_stamp(stamp)
        with self._conn() as conn:
            conn.execute("""INSERT INTO partitions(code,day,frequency,market,asset_type,adjustment,
                             stamp_json,stamp_kind,stamp_observed_at,updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(code,day,frequency) DO UPDATE SET
                             stamp_json=excluded.stamp_json, stamp_kind=excluded.stamp_kind,
                             stamp_observed_at=excluded.stamp_observed_at, updated_at=excluded.updated_at""",
                         (code, self.day, frequency, market_of(code), 'stock', 'native_unadjusted',
                          json.dumps(stamp, ensure_ascii=False, sort_keys=True), kind, observed,
                          datetime.now(SH).isoformat()))

    def advance_watermark(self, code, frequency, seen_iso, kind):
        record = self.get(code, frequency) or {}
        current = _parse(record.get('max_seen_at'))
        incoming = _parse(seen_iso)
        if incoming is None:
            self.add_anomaly(code, frequency, 'corrupt_timestamp',
                             json.dumps({'kind': kind, 'value': seen_iso}, ensure_ascii=False))
            return record.get('max_seen_at')
        if current is None or incoming >= current:
            with self._conn() as conn:
                conn.execute("""INSERT INTO partitions(code,day,frequency,market,asset_type,adjustment,
                                 max_seen_at,max_seen_kind,updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(code,day,frequency) DO UPDATE SET
                                 max_seen_at=excluded.max_seen_at, max_seen_kind=excluded.max_seen_kind,
                                 updated_at=excluded.updated_at""",
                             (code, self.day, frequency, market_of(code), 'stock', 'native_unadjusted',
                              seen_iso, kind, datetime.now(SH).isoformat()))
            return seen_iso
        return record.get('max_seen_at')

    def commit_publication(self, code, frequency, *, rows, quality, fingerprint,
                           stamp=None, rows_changed=0, writer='store.upsert',
                           legacy_lock=None, legacy_quality=None, advance=True):
        """Record one committed data revision atomically with its watermark.

        Called after the Parquet file has been atomically published, still
        under the partition flock. Crash between publish and commit is
        reconciled by ``reconcile_partition`` on the next write.
        """
        record = self.get(code, frequency) or {}
        version = int(record.get('release_version') or 0) + 1
        times = [r['time'] for r in rows]
        through = verified_through_of(self.day, frequency, times)
        observed = quality.get('observed_at')
        stamp_observed, stamp_kind = classify_stamp(stamp) if stamp is not None else (None, None)
        seen, seen_kind = self.effective_watermark(code, frequency, legacy_lock, legacy_quality)
        if advance:
            parsed_seen, parsed_obs = _parse(seen), _parse(observed)
            if parsed_obs and (parsed_seen is None or parsed_obs > parsed_seen):
                seen, seen_kind = observed, quality.get('observed_kind') or 'quality'
        now = datetime.now(SH).isoformat()
        with self._conn() as conn:
            conn.execute("""INSERT INTO partitions(code,day,frequency,market,asset_type,adjustment,
                             max_seen_at,max_seen_kind,verified_through,data_fingerprint,release_version,
                             row_count,status,missing_times,legacy_lock,legacy_quality_observed,updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(code,day,frequency) DO UPDATE SET
                             max_seen_at=excluded.max_seen_at, max_seen_kind=excluded.max_seen_kind,
                             verified_through=excluded.verified_through,
                             data_fingerprint=excluded.data_fingerprint,
                             release_version=excluded.release_version, row_count=excluded.row_count,
                             status=excluded.status, missing_times=excluded.missing_times,
                             legacy_lock=excluded.legacy_lock,
                             legacy_quality_observed=excluded.legacy_quality_observed,
                             updated_at=excluded.updated_at""",
                         (code, self.day, frequency, market_of(code), 'stock', 'native_unadjusted',
                          seen, seen_kind, through, fingerprint, version, len(rows),
                          quality.get('status') or 'unknown',
                          json.dumps(quality.get('missing_times') or [], ensure_ascii=False),
                          legacy_lock, legacy_quality, now))
            if stamp is not None:
                conn.execute("""UPDATE partitions SET stamp_json=?, stamp_kind=?, stamp_observed_at=?
                               WHERE code=? AND day=? AND frequency=?""",
                             (json.dumps(stamp, ensure_ascii=False, sort_keys=True),
                              stamp_kind, stamp_observed, code, self.day, frequency))
            conn.execute("""INSERT INTO revisions(code,day,frequency,release_version,data_fingerprint,
                             observed_at,observed_kind,origin,stamp_json,rows_changed,writer,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (code, self.day, frequency, version, fingerprint, observed,
                          quality.get('observed_kind') or 'quality',
                          (stamp or {}).get('origin') if isinstance(stamp, dict) else None,
                          json.dumps(stamp, ensure_ascii=False, sort_keys=True) if stamp is not None else None,
                          rows_changed, writer, now))
        return version

    def reconcile_partition(self, code, frequency, rows, quality, *, legacy_lock=None):
        """Post-crash repair: index trails the published Parquet -> catch up.

        Returns True when a reconciliation revision was appended.
        """
        record = self.get(code, frequency) or {}
        fingerprint = rows_fingerprint(rows)
        if record.get('data_fingerprint') == fingerprint and record.get('release_version'):
            return False
        self.commit_publication(code, frequency, rows=rows, quality=quality,
                                fingerprint=fingerprint, rows_changed=0,
                                writer='reconcile', legacy_lock=legacy_lock,
                                legacy_quality=quality.get('observed_at'), advance=False)
        return True

    # -- export / rollback ---------------------------------------------------
    def export_manifest(self):
        """Day manifest derived only from committed index rows (single writer)."""
        parts = self.all_partitions()
        return dict(day=self.day, schema_version=SCHEMA_VERSION,
                    generated_at=datetime.now(SH).isoformat(),
                    partitions=len(parts),
                    entries=[{k: p[k] for k in ('code', 'frequency', 'market', 'asset_type',
                                                'adjustment', 'max_seen_at', 'max_seen_kind',
                                                'verified_through', 'data_fingerprint',
                                                'release_version', 'row_count', 'status',
                                                'stamp_kind')} for p in parts])

    def write_manifest(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f'manifest-{self.day}.json'
        tmp = target.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.export_manifest(), ensure_ascii=False, indent=1))
        os.replace(tmp, target)
        return target

    def _stale_against(self, conn, record):
        """True when the stored row is ahead of the incoming snapshot.

        A shadow load runs concurrently with live writes, so a worker can read
        the partition before a batch lands and hand back an older snapshot. A
        plain UPSERT would then record that stale row as truth, which later
        surfaces as a phantom reconciliation diff. Ordering is by observation
        stamp, then release version, then row count.
        """
        row = conn.execute('SELECT max_seen_at, release_version, row_count FROM partitions '
                           'WHERE code=? AND day=? AND frequency=?',
                           (record['code'], self.day, record['frequency'])).fetchone()
        if row is None:
            return False
        current_seen, current_release, current_rows = row
        incoming_seen = record.get('max_seen_at')
        incoming_release = int(record.get('release_version') or 0)
        incoming_rows = int(record.get('row_count') or 0)
        if current_seen and incoming_seen:
            a, b = _parse(current_seen), _parse(incoming_seen)
            if a and b and b < a:
                return True
            if a and b and b == a:
                if incoming_release < int(current_release or 0):
                    return True
                if (incoming_release == int(current_release or 0)
                        and incoming_rows < int(current_rows or 0)):
                    return True
        elif incoming_seen is None and (current_release or current_rows):
            return True
        return False

    def sync_to_legacy(self, root):
        """Rollback: push index watermarks + receipts back to the old sidecars.

        Only moves each watermark FORWARD (max of legacy payload and index);
        rolling back must never re-admit late overwrites.
        """
        from .store import ParquetStore, _write_lock
        store = ParquetStore(root)
        synced = []
        for record in self.all_partitions():
            code, frequency = record['code'], record['frequency']
            path = store._path(code, self.day, frequency)
            if not path.is_file():
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with _write_lock(path.with_suffix('.lock')) as lock:
                payload = lock.read(64).decode('ascii', errors='replace').strip()
                candidates = [v for v in (payload, record.get('max_seen_at')) if _parse(v)]
                if candidates:
                    best = max(candidates, key=datetime.fromisoformat)
                    if best != payload:
                        lock.seek(0)
                        lock.truncate()
                        lock.write(best.encode('ascii'))
                        lock.flush()
                if record.get('stamp_json'):
                    stamp_path = path.with_suffix('.import.json')
                    stamp_path.write_text(record['stamp_json'])
            synced.append((code, frequency))
        if synced:
            self.self_heal(store, set(synced))
        return synced

    def self_heal(self, store, touched, writer='migration.rollback'):
        """Rebuild index rows that disagree with the on-disk partitions.

        Rolling back means the legacy files are the truth again, so an index row
        that no longer matches its file must be corrected before the day is
        served through legacy readers -- otherwise the next cycle reads stale
        watermarks. Only the partitions this call touched are re-read.
        """
        from .store import _read_file
        # Imported lazily: the migration script owns the watermark/fingerprint
        # rules and must stay in sync with the runtime rather than duplicate them.
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'guanmai_partition_snapshot', Path(__file__).resolve().parents[3] /
            'scripts' / 'migrate_partition_index.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        records, anomalies = [], []
        for code, frequency in sorted(touched):
            path = store._path(code, self.day, frequency)
            if not path.is_file():
                continue
            rows, quality = _read_file(path)
            record, _expected, found = module.record_from_legacy(
                code, frequency, self.day, rows, quality, path)
            current = self.get(code, frequency)
            if current is None or current['data_fingerprint'] != record['data_fingerprint']:
                record['release_version'] = int((current or {}).get('release_version') or 0) + 1
                records.append(record)
                anomalies.extend(found)
        if records:
            self.bulk_load(records, anomalies, writer=writer, refresh=True)
        return len(records)
