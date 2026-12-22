"""Durable snapshots of the chart-period response, independent of the minute warehouse."""
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import pyarrow as pa
import pyarrow.parquet as pq

from app.services.data_evidence import SH
from .models import check_code, check_day
from .store import _write_lock


SCHEMA_VERSION = 2
_PERIODS = {'trend', 'five', '5m', '1h', '4h', 'day', 'week', 'month', 'year'}
_VIEW_DEPENDENT = {'day', 'week', 'month', 'year'}
_PRICES = ('o', 'h', 'l', 'c', 'v', 'a', 'pc')
# Daily/weekly bars can have date-only native timestamps. Minute labels repeat on
# every session of a five-day chart. Keep the two primary keys and schemas separate.
_COMMON = [('code', pa.string()), ('trade_day', pa.string()), ('minute', pa.string())]
_PERIOD_BARS = pa.schema([*_COMMON, ('bar_time', pa.string()),
                          *((k, pa.float64()) for k in _PRICES), ('row_json', pa.string())])
_FIVE_DAYS = pa.schema([*_COMMON, *((k, pa.float64()) for k in (*_PRICES, 'avg_price', 'pct')),
                        ('row_json', pa.string())])
_MANIFEST = b'guanmai_period_manifest'
_ENVELOPE = b'guanmai_period_response'


def _json_default(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return int(value) if value.as_tuple().exponent >= 0 else float(value)
    raise TypeError(f'unsupported chart data type: {type(value).__name__}')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False, default=_json_default)


def _stamp(value):
    if value is None:
        return datetime.now(SH)
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return stamp.astimezone(SH) if stamp.tzinfo else stamp.replace(tzinfo=SH)


@contextmanager
def _replacement(path):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.period-', delete=False) as f:
            tmp = f.name
            yield f
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def _bar_key(row):
    stamp = row.get('t') or row.get('time')
    if not isinstance(stamp, str):
        raise ValueError('周期行情缺时间主键')
    day = check_day(stamp) if len(stamp) == 10 else _stamp(stamp).date().isoformat()
    return day, stamp


def _minute_key(day, row):
    minute = row.get('time')
    stamp = row.get('t')
    if stamp:
        source = _stamp(stamp)
        label = source.strftime('%H:%M')
        if (source.date().isoformat() != day or source.second or source.microsecond
                or minute is not None and label != minute):
            raise ValueError('五日线分钟与交易日不匹配')
        minute = label
    if not isinstance(minute, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', minute):
        raise ValueError('五日线缺分钟主键')
    return day, minute


def _pack(code, period, payload):
    body = {k: v for k, v in payload.items() if k != 'cache'}
    is_five = period in ('five', 'trend')
    batches = []
    if is_five:
        sessions = []
        seen = set()
        for session in body['days']:
            day = check_day(session['day'])
            if day in seen:
                raise ValueError('五日线出现重复交易日')
            seen.add(day)
            batches.append((day, session['items']))
            sessions.append({**session, 'items': []})
        body['days'] = sessions
    elif 'items' in body:
        batches.append((None, body['items']))
        body['items'] = []

    rows = {}
    for day, batch in batches:
        for row in batch:
            if row.get('code', code) != code:
                raise ValueError('股票代码与周期分区不一致')
            key = _minute_key(day, row) if is_five else _bar_key(row)
            raw = _json(row)
            if key in rows and rows[key] != raw:
                raise ValueError('同一股票和时刻有冲突的行情')
            rows[key] = raw
    return _json(body), rows


def _generation(envelope, rows):
    digest = hashlib.sha256(envelope.encode())
    for key, row in rows.items():
        digest.update(_json(key).encode())
        digest.update(row.encode())
    return digest.hexdigest()


def _metadata(parquet, path):
    embedded = json.loads(parquet.schema_arrow.metadata[_MANIFEST])
    if embedded['schema_version'] != SCHEMA_VERSION:
        raise ValueError('未知的图表周期缓存版本')
    # The parquet is the atomic commit point. A writer can be interrupted between
    # the two renames. A sidecar then belongs to another generation and is ignored.
    try:
        side = json.loads(path.with_suffix('.manifest.json').read_bytes())
        if (side.keys() == embedded.keys() and side['generation'] == embedded['generation']
                and side['schema_version'] == SCHEMA_VERSION and side['layout'] == embedded['layout']
                and side['bar_count'] == parquet.metadata.num_rows):
            _stamp(side['fetched_at'])
            return side
    except (FileNotFoundError, ValueError, AttributeError, TypeError):
        pass
    return embedded


class PeriodStore:
    def __init__(self, root=None):
        chart_root = os.environ.get('GUANMAI_CHART_ROOT')
        if root is not None:
            self.root = Path(root)
        elif chart_root:
            base = Path(chart_root)
            self.root = base.with_name('chart_period') if base.name == 'chart_bars' else base / 'chart_period'
        else:
            self.root = Path.home() / '.local/share/guanmai/warehouse/chart_period'

    def path(self, code, period, day, *, view='latest'):
        if period not in _PERIODS or view not in {'latest', 'signal'}:
            raise ValueError('无效的图表周期或视图')
        directory = self.root / check_code(code) / period
        if view == 'signal' and period in _VIEW_DEPENDENT:
            directory /= 'signal'
        return directory / ('anchor=' + check_day(day) + '.parquet')

    def version(self, code, period, day, *, view='latest'):
        """Cheap identity for a warm response, including sidecar-only TTL renewals."""
        path = self.path(code, period, day, view=view)
        try:
            data = path.stat()
        except FileNotFoundError:
            return None
        version = (data.st_ino, data.st_mtime_ns, data.st_size)
        try:
            manifest = path.with_suffix('.manifest.json').stat()
        except FileNotFoundError:
            return version
        return version + (manifest.st_ino, manifest.st_mtime_ns, manifest.st_size)

    def entries(self):
        return sum(1 for _ in self.root.rglob('anchor=*.parquet'))

    def read(self, code, period, day, *, view='latest'):
        path = self.path(code, period, day, view=view)
        try:
            # Opening one fd pins the data and envelope midway through concurrent writes.
            with path.open('rb') as f:
                parquet = pq.ParquetFile(f)
                meta = _metadata(parquet, path)
                body = json.loads(parquet.schema_arrow.metadata[_ENVELOPE])
                values = parquet.read(columns=['trade_day', 'row_json'], use_threads=False).to_pydict()
        except (FileNotFoundError, pa.ArrowInvalid, KeyError, ValueError):
            return None
        sessions = {entry['day']: entry for entry in body.get('days', [])} if meta['layout'] == 'five_days' else None
        for day_key, raw in zip(values['trade_day'], values['row_json']):
            target = body if sessions is None else sessions[day_key]
            target['items'].append(json.loads(raw))
        return body, meta

    def write(self, code, period, day, payload, *, source, source_api, fetched_at=None,
              through_day=None, missing_days=(), supplemented_days=(), view='latest', warehouse_checked=False):
        """Publish a complete response revision. Never splice prices across adjustment vintages."""
        path = self.path(code, period, day, view=view)
        envelope, rows = _pack(code, period, payload)
        five_days = period in ('five', 'trend')
        key_column = 'minute' if five_days else 'bar_time'
        generation = _generation(envelope, rows)
        seen = _stamp(fetched_at)
        latest = max((k[0] for k in rows), default=None)
        forming = payload.get('forming') or {}
        if forming.get('t'):
            latest = max(latest or '', _bar_key(forming)[0])
        through = through_day or payload.get('through_day') or latest
        meta = dict(schema_version=SCHEMA_VERSION, layout='five_days' if five_days else 'period_bars',
                    generation=generation, fetched_at=seen.isoformat(),
                    source=source, source_api=source_api, through_day=through, bar_count=len(rows),
                    missing_days=sorted(set(missing_days)), supplemented_days=sorted(set(supplemented_days)))
        if warehouse_checked:
            meta['warehouse_checked'] = True
        path.parent.mkdir(parents=True, exist_ok=True)
        with _write_lock(path.with_suffix('.lock')):
            previous = {}
            old = None
            try:
                with path.open('rb') as f:
                    parquet = pq.ParquetFile(f)
                    old = _metadata(parquet, path)
                    if seen < _stamp(old['fetched_at']):
                        return 0
                    if old['generation'] != generation:
                        values = parquet.read(columns=['trade_day', key_column, 'row_json'], use_threads=False).to_pydict()
                        previous = dict(zip(zip(values['trade_day'], values[key_column]), values['row_json']))
            except (FileNotFoundError, pa.ArrowInvalid, ValueError, KeyError):
                old = None

            changed = 0
            if not old or old['generation'] != generation or old.get('warehouse_checked', False) != warehouse_checked:
                records = []
                schema = _FIVE_DAYS if five_days else _PERIOD_BARS
                prices = (*_PRICES, 'avg_price', 'pct') if five_days else _PRICES
                for key, raw in rows.items():
                    changed += previous.pop(key, None) != raw
                    item = json.loads(raw)
                    day_key, timestamp = key
                    record = {k: item[k] for k in prices if isinstance(item.get(k), (int, float))}
                    record.update(code=code, trade_day=day_key, row_json=raw)
                    record[key_column] = timestamp
                    if not five_days:
                        record['minute'] = _stamp(timestamp).strftime('%H:%M') if len(timestamp) > 10 else None
                    records.append(record)
                changed += len(previous)
                schema = schema.with_metadata({_ENVELOPE: envelope.encode(), _MANIFEST: _json(meta).encode()})
                table = pa.Table.from_pylist(records, schema=schema)
                with _replacement(path) as f:
                    pq.write_table(table, f, compression='zstd')
            with _replacement(path.with_suffix('.manifest.json')) as f:
                f.write(_json(meta).encode())
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return changed
