"""Atomic Parquet partitions. Primary key is (code, date, frequency, time)."""
from contextlib import contextmanager
from datetime import datetime
import fcntl
from itertools import groupby
import json
import os
from pathlib import Path
import tempfile

import pyarrow as pa
import pyarrow.parquet as pq

from app.services.data_evidence import SH
from .minute_pack import pack_path, supplement
from .models import BarBatch, check_code, check_day
from .validation import INTRADAY, SESSION_INTRADAY, finite, validate_session

_TEXT = ('code','date','time','frequency','source')
_NUMBERS = ('open','high','low','close','previous_close','volume_lots','amount_yuan',
            'cumulative_amount_yuan','cumulative_volume_lots','avg_price')
_SCHEMA = pa.schema([(k,pa.string()) for k in _TEXT] + [(k,pa.float64()) for k in _NUMBERS])
_METADATA = b'chart_quality'


@contextmanager
def _write_lock(path):
    with path.open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            lock.seek(0)
            yield lock
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _read_file(path):
    # Opening once also pins the old inode if a writer replaces the path mid-read.
    with path.open('rb') as f:
        table = pq.ParquetFile(f).read()
    return table.to_pylist(), json.loads(table.schema.metadata[_METADATA])


def _replace(path, rows, quality):
    schema = _SCHEMA.with_metadata({_METADATA:json.dumps(quality,ensure_ascii=False,allow_nan=False).encode()})
    table = pa.Table.from_pylist(rows, schema=schema)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.bars-', delete=False) as f:
            tmp = f.name
            pq.write_table(table, f, compression='zstd')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


class ParquetStore:
    def __init__(self, root=None):
        self.root = Path(root or os.environ.get('GUANMAI_CHART_ROOT') or
                         Path.home()/'.local/share/guanmai/warehouse/chart_bars')

    def _path(self, code, day, frequency):
        return self.root / ('date='+check_day(day)) / (check_code(code)+'-'+frequency+'.parquet')

    def intraday_version(self, code, date):
        signature = []
        files = [(interval, self._path(code,date,interval)) for interval in SESSION_INTRADAY]
        packed = pack_path(self.root,date)
        files.extend((name, packed.with_name(name+'.parquet')) for name in ('1m','turnover','rechecked'))
        for interval, path in files:
            try:
                stat = path.stat()
                signature.append((interval,stat.st_ino,stat.st_mtime_ns,stat.st_size))
            except FileNotFoundError:
                pass
        return tuple(signature)

    def upsert(self, batch: BarBatch, *, missing_only=False, import_stamp=None) -> int:
        check_code(batch.code)
        if batch.frequency not in (*INTRADAY,'1d'):
            raise ValueError('未知周期')
        changed = 0
        groups = groupby(sorted(batch.rows,key=lambda r:r['date']),key=lambda r:r['date'])
        if not batch.rows and batch.quality.get('warnings') and batch.quality.get('date'):
            groups = [(batch.quality['date'], ())]
        for day, grouped in groups:
            rows = list(grouped)
            path = self._path(batch.code,day,batch.frequency)
            if not rows and not path.is_file():
                continue
            path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            seen = datetime.fromisoformat(batch.quality['observed_at'])
            if seen.tzinfo is None:
                raise ValueError('批次采集时间缺少时区')
            if any(r.get('code')!=batch.code or r.get('frequency')!=batch.frequency or
                   not isinstance(r.get('time'),str) or r['time'][:10]!=day for r in rows):
                raise ValueError('数据主键与分区不一致')
            from .partition_index import PartitionIndex, rows_fingerprint
            with _write_lock(path.with_suffix('.lock')) as lock:
                # Checked under the flock: once the day is switched, no writer
                # can take the legacy path afterwards.
                index = PartitionIndex.enabled_for(self.root, day)
                old, quality = _read_file(path) if path.exists() else ([],{})
                previous = {r['time']:r for r in old}
                merged = previous.copy()
                stamp = lock.read(64).decode('ascii', errors='replace').strip()
                previous_seen = quality.get('observed_at')
                if index is not None:
                    # Migrated day: the index owns the watermark. Reconcile a
                    # publication that committed after a crash before its index
                    # transaction, and fold in any legacy-sidecar writes from
                    # writers that have not been migrated yet.
                    if old:
                        index.reconcile_partition(batch.code, batch.frequency, old, quality,
                                                  legacy_lock=stamp or None)
                    previous_seen, _kind = index.effective_watermark(
                        batch.code, batch.frequency, stamp or None, quality.get('observed_at'))
                elif stamp:
                    try:
                        previous_seen = max(filter(None, (previous_seen,stamp)),
                                            key=datetime.fromisoformat)
                    except ValueError:
                        # An interrupted watermark write cannot invalidate the atomic data file.
                        previous_seen = quality.get('observed_at')
                newer = not previous_seen or seen >= datetime.fromisoformat(previous_seen)
                incoming_warnings = set(batch.quality.get('warnings',[]))
                if batch.frequency in INTRADAY:
                    incoming = validate_session(batch.code,day,batch.frequency,rows,now=seen)
                    rows = incoming.rows
                    incoming_warnings.update(incoming.quality['warnings'])
                elif any(r['time']!=day+' 15:00:00' or not all((finite(r.get(k)) or 0)>0 for k in ('open','high','low','close'))
                         or not r['low']<=min(r['open'],r['close'])<=max(r['open'],r['close'])<=r['high'] for r in rows):
                    raise ValueError('无效的日线')
                if import_stamp is not None and (not rows or
                        (not newer and all(row['time'] in previous for row in rows))):
                    # A rejected/stale PG batch cannot claim an existing partition.
                    continue
                if missing_only:
                    rows = [row for row in rows if row['time'] not in previous]
                    if not rows:
                        continue
                for row in rows:
                    key = row['time']
                    if key not in previous or newer:
                        candidate = {k:row.get(k) for k in _SCHEMA.names}
                        prior = previous.get(key)
                        if prior and all(candidate[k]==prior[k] for k in ('source','open','high','low','close')):
                            for field in ('previous_close','volume_lots','amount_yuan'):
                                if candidate[field] is None:
                                    candidate[field] = prior[field]
                        merged[key] = candidate
                if not merged:
                    continue
                ordered = [merged[k] for k in sorted(merged)]
                current_quality = dict(batch.quality if newer else quality)
                if newer:
                    current_quality['warnings'] = sorted(incoming_warnings)
                if batch.frequency in INTRADAY:
                    # Filling an early hole may restore VWAP and cumulative amount on later rows.
                    recomputed = validate_session(batch.code,day,batch.frequency,ordered,
                                                   now=datetime.fromisoformat(current_quality['observed_at']))
                    ordered = recomputed.rows
                    recomputed.quality['warnings'] = sorted(set(recomputed.quality['warnings'] + current_quality.get('warnings',[])))
                    current_quality = recomputed.quality
                else:
                    current_quality.update(expected=1,observed=1,missing_times=[],as_of=ordered[-1]['time'],status='ready')
                # validate_session rebuilds quality. A partial update cannot
                # turn ZIP rows already in this partition into proven receipts.
                kind = (batch.quality if newer else quality).get('observed_kind')
                touches_archive = quality.get('observed_kind') in ('archive_mtime', 'import_time')
                if (touches_archive and (not newer or previous.keys() - {r['time'] for r in rows})):
                    kind = quality['observed_kind']
                if kind:
                    current_quality['observed_kind'] = kind
                receipt = import_stamp
                if receipt and kind in ('archive_mtime', 'import_time') and receipt.get('origin') == 'pg_evidence':
                    # An older PG observation can fill a hole but cannot replace
                    # the archive receipt. Preserve the previous stamp under lock.
                    receipt = None
                count = sum(previous.get(r['time'])!=r for r in ordered)
                metadata_changed = any(current_quality.get(k)!=quality.get(k)
                                       for k in current_quality if k!='observed_at')
                if count or metadata_changed:
                    _replace(path,ordered,current_quality)
                    changed += count
                if index is not None:
                    if receipt or count or metadata_changed or not index.get(batch.code,batch.frequency):
                        index.commit_publication(
                            batch.code, batch.frequency, rows=ordered, quality=current_quality,
                            fingerprint=rows_fingerprint(ordered), rows_changed=count, stamp=receipt,
                            legacy_lock=stamp or None,
                            legacy_quality=quality.get('observed_at'),
                            advance=newer and not missing_only)
                    if newer and not missing_only:
                        index.advance_watermark(batch.code, batch.frequency,
                                                seen.isoformat(),
                                                kind or 'observation')
                elif newer and not missing_only and previous_seen!=seen.isoformat():
                    # A later identical observation fences out late corrections without
                    # rewriting Parquet or waking SSE consumers on every poll.
                    lock.seek(0)
                    lock.truncate()
                    lock.write(seen.isoformat().encode('ascii'))
                    lock.flush()
                if receipt and index is None:
                    # The same partition lock protects both files. If publication
                    # is interrupted the Parquet footer still carries the grade.
                    sidecar = path.with_suffix('.import.json')
                    tmp = sidecar.with_suffix('.tmp')
                    tmp.write_text(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
                    os.replace(tmp, sidecar)
        return changed

    def read_frequency(self, code, day, frequency):
        """Read one native resolution without selecting another resolution or writing."""
        if frequency not in INTRADAY:
            raise ValueError('无效分钟周期')
        from app.datahub.parquet_query import minute_range
        return minute_range(code,day,day,frequency=frequency,root=self.root)

    def intraday_frames(self, code, date, *, now=None) -> dict[str, BarBatch]:
        """Read each available native partition once, without changing the storage format."""
        frames = {}
        for frequency in SESSION_INTRADAY:
            try:
                from app.datahub.parquet_query import minute_range
                with self._path(code,date,frequency).open('rb') as stream:
                    quality=json.loads(pq.ParquetFile(stream).schema_arrow.metadata[_METADATA])
                    rows=minute_range(code,date,date,frequency=frequency,opened=stream)
            except FileNotFoundError:
                rows, quality = [], {}
            if frequency == '1m':
                rows, landed = supplement(self.root, code, date, rows)
                if landed:
                    # Never assign a verified receipt clock to the ZIP supplement.
                    quality['observed_at'] = max(landed, quality.get('observed_at', landed),
                                                 key=datetime.fromisoformat)
                    quality['observed_kind'] = 'import_time'
            if not rows:
                continue
            batch = validate_session(code,date,frequency,rows,now=now)
            batch.quality['warnings'] = sorted(set(batch.quality['warnings'] + quality.get('warnings',[])))
            batch.quality['observed_at'] = quality['observed_at']
            if quality.get('observed_kind'):
                batch.quality['observed_kind'] = quality['observed_kind']
            if batch.rows:
                frames[frequency] = batch
        return frames

    def read_intraday(self, code, date) -> BarBatch | None:
        def coverage(batch):
            # Zero-length opening print does not penalize a full 5-minute day.
            minute = batch.frequency == '1m'
            opening = minute and batch.rows[0]['time'][11:16]=='09:30'
            return len(batch.rows)*INTRADAY[batch.frequency] - int(opening), minute
        frames = self.intraday_frames(code, date)
        # Do not hide a single explicit historical gap behind a coarser
        # 48-point line. Keep the original preference for sparse/live data.
        minute = frames.get('1m')
        if (minute and minute.quality.get('observed_kind') == 'import_time'
                and len(set(minute.quality['missing_times']) - {'09:30'}) == 1):
            return minute
        return max(frames.values(), key=coverage, default=None)

    def read_daily(self, code, start, end) -> BarBatch | None:
        check_code(code)
        if check_day(start)>check_day(end):
            raise ValueError('日期范围无效')
        rows, quality = [], []
        for part in sorted(self.root.glob('date=*')):
            day = part.name[5:]
            if not start<=day<=end:
                continue
            try:
                from app.datahub.parquet_query import daily_range
                with self._path(code,day,'1d').open('rb') as stream:
                    q=json.loads(pq.ParquetFile(stream).schema_arrow.metadata[_METADATA])
                    daily=daily_range(code,day,day,opened=stream)
            except FileNotFoundError:
                continue
            rows.extend(daily)
            quality.append(q)
        if not rows:
            return None
        return BarBatch(code,'1d',rows,dict(expected=None, observed=len(rows),missing_times=[],
                        warnings=sorted({w for q in quality for w in q.get('warnings',[])}),
                        as_of=rows[-1]['time'], observed_at=max(q['observed_at'] for q in quality),
                        stale=False,status='stored',amount_mode='increment',timezone='Asia/Shanghai'))
