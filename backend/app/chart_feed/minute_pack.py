"""Read immutable, unadjusted, daily 1m archives without publishing new receipts."""
from datetime import datetime
import json
import logging
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from app.market_hours import time_grid
from .models import check_code, check_day
from . import turnover

log = logging.getLogger(__name__)
_TIMES = frozenset(hm + ':00' for hm in time_grid(1))


def pack_path(root, day):
    return Path(root) / ('date=' + check_day(day)) / 'packed' / '1m.parquet'


def read_packed(root, code, day, *, rechecked=False):
    """Pin the inode across receipt validation and the row-group read.

    The first column is sorted by code. Discard other groups *before*
    decompressing OHLCV. Some small fixture files lack statistics.
    """
    from .store import _SCHEMA

    check_code(code)
    path = pack_path(root, day)
    if rechecked:
        path=path.with_name('rechecked.parquet')
    try:
        with path.open('rb') as stream:
            file = pq.ParquetFile(stream)
            schema = file.schema_arrow
            receipt = json.loads((schema.metadata or {})[b'pack_receipt'])
            if (not schema.equals(_SCHEMA) or not isinstance(receipt, dict)
                    or receipt.get('day') != day or receipt.get('origin') != ('liangmai_rechecked' if rechecked else 'netdisk_zip')
                    or receipt.get('adjustment') != 'n'
                    or datetime.fromisoformat(receipt['observed_at']).tzinfo is None):
                raise ValueError('日包收件凭据或结构不符')
            rows = []
            for i in range(file.num_row_groups):
                stats = file.metadata.row_group(i).column(0).statistics
                if stats and stats.has_min_max and not stats.min <= code <= stats.max:
                    continue
                group = file.read_row_group(i, use_threads=False)
                rows.extend(group.filter(pc.equal(group['code'], code)).to_pylist())
            seen = set()
            for row in rows:
                stamp = row['time']
                if (row['date'] != day or row['frequency'] != '1m'
                        or not stamp.startswith(day + ' ') or stamp[11:] not in _TIMES
                        or stamp in seen):
                    raise ValueError('日包分钟主键不符或重复')
                seen.add(stamp)
            if rechecked and rows and (len(seen)!=len(_TIMES) or
                                      any(r['source']!='liangmai_rechecked' for r in rows)):
                raise ValueError('incomplete corrected session')
            return rows, receipt['observed_at']
    except FileNotFoundError:
        pass
    except (OSError, pa.ArrowException, KeyError, ValueError, TypeError, AttributeError) as exc:
        # A broken optional pack must never mask a valid individual partition.
        log.warning('忽略无效分钟日包 %s/%s (%s)', day, code, type(exc).__name__)
    return [], None


def supplement(root, code, day, rows, *, cutoff=None):
    # Never replace an individually observed session. Never combine an original
    # pack and a corrected provider session. Strict reads bypass this function.
    if not rows:
        checked,at=read_packed(root,code,day,rechecked=True)
        if checked:
            return [r for r in checked if not cutoff or r['time']<=cutoff],at
    bars,observed=_supplement(root,code,day,rows,cutoff=cutoff)
    bars,repair_at=turnover.apply_verified(root,code,day,bars)
    return bars,max(filter(None,(observed,repair_at)),default=None)


def _supplement(root, code, day, rows, *, cutoff=None):
    """Per-symbol candles always win. A ZIP timestamp is only an import clock."""
    if len(rows) >= len(_TIMES):
        return rows, None
    packed, observed = read_packed(root, code, day)
    if not packed:
        return rows, None
    existing = {r['time'] for r in rows}
    extra = [r for r in packed if r['time'] not in existing
             and (cutoff is None or r['time'] <= cutoff)]
    if not extra:
        return rows, None
    return sorted(rows + extra, key=lambda r: r['time']), observed
