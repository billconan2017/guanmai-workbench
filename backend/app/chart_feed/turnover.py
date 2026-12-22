"""Conservative, display-only minute turnover corrections from dated archives.

A missing lot count is not a zero. A price-derived quantity is NEVER a native
volume. Display optional bounds separately and keep them out of VWAP/replay.
"""
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from functools import lru_cache
import json
import logging
import math
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .models import check_day

log = logging.getLogger(__name__)
PRICES = ('open','high','low','close')
SCHEMA = pa.schema([(k,pa.string()) for k in ('code','time','source','kind')] +
    [(k,pa.float64()) for k in (*PRICES, 'volume_lots','amount_yuan','reported_lots','reported_yuan',
                               'bucket_lots','bucket_yuan')] + [('candidate_shares',pa.int32())])


def path_for(root,day):
    return Path(root)/('date='+check_day(day))/'packed'/'turnover.parquet'


def share_bound(low,high,yuan):
    """Diagnostic only. Allow one yuan rounding error, never divide by close."""
    if not 0<low<=high or not 0<yuan<=100*high+1:
        return None
    a=Decimal(str(yuan))
    lo=max(1,int(((a-1)/Decimal(str(high))).to_integral_value(rounding=ROUND_CEILING)))
    hi=int(((a+1)/Decimal(str(low))).to_integral_value(rounding=ROUND_FLOOR))
    return lo if lo==hi and hi<100 else None


def check_values(row, five, *, bucket_volume, bucket_amount, day_volume, day_amount):
    """Confirm units by roll-up or an independent unadjusted day. No distribution of totals.

    ZIP series are published as integer lots. Two rounded cumulative prints can
    differ by one lot. Require exact volume reconciliation with the native
    five-minute bucket before considering that wider bound. An amount is checked
    separately; the 5m amount may be off by up to 6 yuan due to integer reporting.
    """
    o,h,l,c,v,a=row
    if not all(math.isfinite(n) for n in row) or not 0<l<=min(o,c)<=max(o,c)<=h or min(v,a)<0:
        return None
    via_bucket = five is not None and bucket_volume and bucket_amount
    via_day = day_volume and day_amount
    if not via_bucket and not via_day:
        return None
    if v==0 and a==0:
        return 0.,0.,'zero_pair',None
    if v==0:
        if a>100*h+1:
            return None
        # The provider's rounded zero is ambiguous. Preserve only the actual
        # amount and give a conditional share count iff one integer fits.
        candidate=share_bound(l,h,a) if via_bucket and via_day else None
        return None,a,'rounded_lots',candidate
    if a==0:
        return None
    tolerance=1 if via_bucket else .5
    if not (100*max(v-tolerance,0)*l-1 <= a <= 100*(v+tolerance)*h+1):
        return None
    return v,a,'bucket' if via_bucket else 'day',None


def signature(path):
    try:
        s=path.stat()
        return (s.st_ino,s.st_size,s.st_mtime_ns)
    except FileNotFoundError:
        return None


def receipt(file,day):
    stamp=json.loads(file.schema_arrow.metadata[b'turnover_receipt'])
    if (not file.schema_arrow.equals(SCHEMA) or stamp['day']!=day or
        stamp.get('adjustment')!='n' or stamp.get('grade')!='import_time' or
        stamp['count']!=file.metadata.num_rows or
        datetime.fromisoformat(stamp['observed_at']).tzinfo is None):
        raise ValueError('invalid turnover receipt')
    return stamp


@lru_cache(maxsize=16)
def _load(path,revision,day):
    with path.open('rb') as stream:
        file=pq.ParquetFile(stream)
        meta=receipt(file,day)
        rows={}
        for bar in file.read().to_pylist():
            by_stock=rows.setdefault(bar['code'],{})
            if bar['time'] in by_stock or bar['time'][:10]!=day:
                raise ValueError('duplicate or off-day repair')
            by_stock[bar['time']]=bar
        return rows,meta['observed_at']


def apply_verified(root,code,day,rows):
    """Patch empty fields only on identical source, symbol, day and OHLC."""
    path=path_for(root,day)
    rev=signature(path)
    if not rev or not rows:
        return rows,None
    try:
        patches,at=_load(path,rev,day)
    except (OSError,pa.ArrowException,KeyError,ValueError,TypeError,AttributeError):
        log.warning('忽略无效量额复核文件 %s',day)
        return rows,None
    selected=patches.get(code)
    if not selected:
        return rows,None
    output=[]
    changed=False
    for bar in rows:
        fix=selected.get(bar['time'])
        if (fix and bar.get('source')==fix['source'] and bar.get('code')==code
                and bar.get('volume_lots') is None and bar.get('amount_yuan') is None
                and all(fix[key]==bar[key] for key in PRICES)):
            bar=dict(bar,volume_lots=fix['volume_lots'],amount_yuan=fix['amount_yuan'],
                     turnover_evidence=fix['kind'],turnover_received_at=at)
            if fix['kind']=='rounded_lots':
                bar['reported_lots']=fix['reported_lots']
                if fix['candidate_shares'] is not None:
                    bar['candidate_shares']=fix['candidate_shares']
            changed=True
        output.append(bar)
    return output,at if changed else None


@lru_cache(maxsize=8)
def _flags(path, revision, day):
    doc = json.loads(path.read_text())
    if doc['day'] != day or doc['reference'] != 'fuyao' or doc['adjustment'] != 'n':
        raise ValueError('invalid review day or basis')
    return frozenset(doc['codes'])


def annotate_review(body, code, root):
    """Warn only when the chart actually contains a disputed original, never on a verified replacement."""
    sessions = {s['day'] for s in body.get('days') or [] if isinstance(s,dict) and s.get('day')
                and 'netdisk_zip' in (s.get('source') or '')}
    sessions.update(row['t'][:10] for row in body.get('items') or []
                    if isinstance(row,dict) and row.get('t') and 'netdisk_zip' in (row.get('source') or ''))
    pending = []
    for day in sorted(sessions):
        try:
            path = Path(root).parent/'derived'/'minute_recheck'/check_day(day)/'disputed.json'
            stamp = signature(path)
            if stamp and code in _flags(path,stamp,day):
                pending.append(day)
        except (OSError, KeyError, ValueError, TypeError):
            log.warning('分钟量价核验标记不可读 %s',day)
    return {**body,'unverified_days':pending} if pending else body
