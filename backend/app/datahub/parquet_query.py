"""Local Parquet range scans with projected columns and predicate pushdown, no database server."""
from collections import defaultdict
from datetime import date, timedelta
import json
import os
import sqlite3
from pathlib import Path
from threading import local

import duckdb
from app.chart_feed.minute_pack import read_packed, supplement
from app.chart_feed.models import check_code, check_day

connections=local()


def _rows(paths, where, args, order, columns='*'):
    if not paths:
        return []
    if not hasattr(connections,'db'):
        # duckdb 2.x spawns async_threads (default nproc*4) per connection regardless of
        # 'threads'; thread-local connections are never closed, so cap async I/O at 1.
        connections.db=duckdb.connect(':memory:',config={'threads':1,'async_threads':'1','autoload_known_extensions':False,'autoinstall_known_extensions':False})
    # Paths are physical files produced by this warehouse. Column/predicate fragments
    # below are constants. Neither glob patterns nor SQL identifiers come from a request.
    try:
        cur=connections.db.execute(f'SELECT {columns} FROM read_parquet(?,hive_partitioning=false) WHERE {where} ORDER BY {order}',
                                   [[str(path) for path in paths],*args])
        fields=[col[0] for col in cur.description]
        return [dict(zip(fields,row)) for row in cur.fetchall()]
    except duckdb.Error as exc:
        raise OSError('本地Parquet列或数据段无法读取') from exc


def _days(start,end):
    a,b=date.fromisoformat(check_day(start)),date.fromisoformat(check_day(end))
    if a>b:
        raise ValueError('起始日期晚于结束日期')
    return [(a+timedelta(days=i)).isoformat() for i in range((b-a).days+1)]


def _root(root):
    return Path(root or os.getenv('GUANMAI_CHART_ROOT') or Path.home()/'.local/share/guanmai/warehouse/chart_bars')


def _chart_stamp(target, rows):
    """The active index owns the stamp after cutover, even if an old sidecar remains."""
    from app.chart_feed.partition_index import PartitionIndex, classify_stamp, rows_fingerprint

    code, frequency = target.stem.split('-')
    day = check_day(target.parent.name.removeprefix('date='))
    record = PartitionIndex(target.parents[1], day).replay_record(check_code(code), frequency)
    if record is None:
        try:
            stamp = json.loads(target.with_suffix('.import.json').read_text())
        except FileNotFoundError:
            return None
        if not isinstance(stamp, dict):
            raise ValueError('导入凭据格式错误')
        return stamp
    if record['data_fingerprint'] != rows_fingerprint(rows):
        raise ValueError('索引与分区内容不一致')
    stamp = json.loads(record['stamp_json']) if record['stamp_json'] is not None else None
    if record['stamp_json'] is not None and not isinstance(stamp, dict):
        raise ValueError('索引收件凭据格式错误')
    if classify_stamp(stamp) != (record['stamp_observed_at'], record['stamp_kind']):
        raise ValueError('索引收件凭据不一致')
    return stamp


def _chart_grade(rows, quality, stamp):
    """A ZIP anywhere in the published partition rules out receipt-grade replay."""
    from app.chart_feed.partition_index import ZIP_ORIGINS, classify_stamp
    from app.services.data_evidence import quote_time

    footer = quote_time(quality.get('observed_at'))
    grade = quality.get('observed_kind')
    if not footer or grade not in (None, 'receipt', 'archive_mtime', 'import_time'):
        return None, 'missing'
    if stamp is not None and (not isinstance(stamp, dict) or not stamp.get('origin')):
        return None, 'missing'
    observed, kind = classify_stamp(stamp)
    if 'import_time' in (kind, grade):
        return footer.isoformat(), 'import_time'
    if ('archive_mtime' in (kind, grade) or quality.get('origin') in ZIP_ORIGINS
            or any(str(r.get('source') or '').lower().startswith(('本地归档', 'zip', *ZIP_ORIGINS))
                   for r in rows)):
        return footer.isoformat(), 'archive_mtime'
    if stamp is None:
        # The native collector has no import sidecar. An explicitly graded
        # import without its supporting stamp cannot use the collector fallback.
        if grade or quality.get('origin') == 'pg_evidence':
            return None, 'missing'
        return footer.isoformat(), 'receipt'
    if kind != 'receipt':
        return None, 'missing'
    # An old PG receipt must not backdate a later correction in the footer.
    received = quote_time(observed)
    landed = quote_time(stamp.get('observed_at', observed))
    if not received or not landed:
        return None, 'missing'
    return max(footer, received, landed).isoformat(), 'receipt'


def _verified_chart(target, opened=None):
    """Verify and return the same bytes. Never reopen a checked path for the rows."""
    from app.chart_feed.store import _read_file

    try:
        stat = os.fstat(opened.fileno()) if opened is not None else target.stat()
        source = Path(f'/proc/self/fd/{opened.fileno()}') if opened is not None else target
        rows, quality = _read_file(source)
        stamp = _chart_stamp(target, rows)
        if not isinstance(quality, dict) or not os.path.samestat(stat, target.stat()):
            return [], None, 'missing'
        first, kind = _chart_grade(rows, quality, stamp)
        return rows, first, kind
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        # No writes or self-healing on a strict read, even for corrupt evidence.
        return [], None, 'missing'


def _evidence(target):
    _, first, kind = _verified_chart(target)
    return first, kind


def _series(code,start,end,frequency,root):
    code=check_code(code)
    paths=[_root(root)/('date='+d)/(code+'-'+frequency+'.parquet') for d in _days(start,end)]
    return _rows([p for p in paths if p.is_file()], 'code=? AND date BETWEEN ? AND ? AND frequency=?',
                 [code,start,end,frequency],'time')


def minute_range(code,start,end,*,root=None,frequency='1m',layout='chart',opened=None,asof=None,strict=False):
    if strict and asof is None:
        # Fail before any file is opened: strict replay must never silently
        # degrade to 'read everything'. Applies to every layout.
        from app.services.strict_replay import StrictReplayError
        raise StrictReplayError([dict(code=code,reason='缺少 as_of：严格回放必须显式传入决策时点')])
    if layout=='chart' and frequency in ('1m','5m','60m'):
        where='code=? AND date BETWEEN ? AND ? AND frequency=?'
        args=[check_code(code),check_day(start),check_day(end),frequency]
        if asof is not None:
            # Chart rows carry the bucket end time; a bar is usable only once it
            # has ended. The chart warehouse has no per-row receipt clock, so a
            # strict caller must also prove the file revision existed by asof.
            from app.services.strict_replay import parse_asof, StrictReplayError
            at=parse_asof(asof)
            where+=' AND time<=?'
            args.append(at.strftime('%Y-%m-%d %H:%M:%S'))
            if strict:
                # opened= is a single caller-supplied file; keep its own lookup
                # path so no path is ever invented from a request.
                targets=[Path(opened.name)] if opened is not None else [
                    _root(root)/('date='+d)/(check_code(code)+'-'+frequency+'.parquet') for d in _days(start,end)]
                rejected=[]
                visible=[]
                for target in targets:
                    if opened is None and not target.is_file():
                        if frequency == '1m':
                            d = target.parent.name[5:]
                            packed, landed = read_packed(_root(root), code, d)
                            if packed:
                                rejected.append(dict(code=code, day=d, reason='证据不足:import_time',
                                                     kind='import_time', first_available_at=landed))
                        continue
                    if target.name == '1m.parquet' and target.parent.name == 'packed':
                        rejected.append(dict(code=code, day=str(target), reason='证据不足:import_time',
                                             kind='import_time', first_available_at=None))
                        continue
                    rows,first,kind=_verified_chart(target, opened)
                    if kind!='receipt':
                        # ZIP member mtime / import time / missing sidecar is not
                        # a receive receipt: no query instant can make it enough.
                        rejected.append(dict(code=code,day=str(target),reason=f'证据不足:{kind}',
                                             kind=kind,first_available_at=first))
                    elif parse_asof(first)>at:
                        rejected.append(dict(code=code,day=str(target),reason='当前文件为较晚修订，无法证明决策时点可见',
                                             kind=kind,first_available_at=first))
                    else:
                        visible.extend(r for r in rows if r['code']==code and r['frequency']==frequency
                                       and start<=r['date']<=end and r['time']<=args[-1])
                if rejected:
                    exc=StrictReplayError(rejected)
                    exc.excluded_partitions=len(rejected)
                    raise exc
                return sorted(visible,key=lambda row: row['time'])
        if opened is None:
            days = _days(start,end)
            base = _root(root)
            files = [base/('date='+d)/(code+'-'+frequency+'.parquet') for d in days]
            rows = _rows([p for p in files if p.is_file()],where,args,'time')
            if frequency != '1m':
                return rows
            by_day = defaultdict(list)
            for row in rows:
                by_day[row['date']].append(row)
            cutoff = args[-1] if asof is not None else None
            result = []
            for day in days:
                if cutoff and day > cutoff[:10]:
                    break
                merged, _ = supplement(base, code, day, by_day[day], cutoff=cutoff)
                result.extend(merged)
            return result
        return _rows([f'/proc/self/fd/{opened.fileno()}'],where,args,'time')
    if layout not in ('sample','ticks'):
        raise ValueError('分钟分区类型无效')
    codes=[check_code(c) for c in (code if isinstance(code,(list,tuple)) else [code])]
    base=Path(root or os.environ.get('GUANMAI_MARKET_MINUTE_ROOT',Path.home()/'.local/share/guanmai/warehouse/minutes_market'))
    if layout=='ticks':
        base=base/'ticks'
    paths=[base/d/'minute.parquet' for d in _days(start,end)]
    files=[f'/proc/self/fd/{opened.fileno()}'] if opened is not None else [p for p in paths if p.is_file()]
    predicate='code=ANY(?) AND trade_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)'
    args=[codes,start,end]
    if asof is not None:
        predicate += ' AND source_at<=? AND observed_at<=?'
        args.extend((asof,asof))
        if strict:
            # Sample/ticks rows carry both clocks; visibility is provable per row.
            # Latest visible revision per business key, matching read_calibrated.
            predicate += """ QUALIFY row_number() OVER (PARTITION BY code,minute
                             ORDER BY observed_at DESC)=1"""
    columns = '*'
    if layout == 'sample':
        # Preserve archived repeat/backfill for explicitly labelled audit consumers.
        columns = """*, CASE WHEN quality='repeat' THEN epoch(minute-source_at)
                            ELSE 0 END AS repeat_lag_seconds"""
    return _rows(files,predicate,args,'code,minute',columns)


def daily_range(code,start,end,*,root=None,opened=None,layout='chart'):
    if layout=='period':
        if opened is None:
            raise ValueError('缺少已验证的周期分区')
        return _rows([f'/proc/self/fd/{opened.fileno()}'],'code=? AND trade_day BETWEEN ? AND ?',
                     [check_code(code),check_day(start),check_day(end)],'bar_time','code,bar_time,row_json')
    if layout!='chart':
        raise ValueError('未知日线分区')
    if opened is None:
        return _series(code,start,end,'1d',root)
    # Pin the reader's validated inode: a concurrent writer may already have replaced the path.
    return _rows([f'/proc/self/fd/{opened.fileno()}'],'code=? AND date BETWEEN ? AND ? AND frequency=?',
                 [check_code(code),check_day(start),check_day(end),'1d'],'time')


def snapshot_range(name,start,end,*,root=None,opened=None):
    from app.services.market_panels import PANEL_SOURCES
    if name not in PANEL_SOURCES:
        raise ValueError('未知市场面板')
    days=_days(start,end)
    if opened is not None:
        if len(days)!=1:
            raise ValueError('单个文件只能用于一个交易日')
        return [dict(row,day=start) for row in _rows([f'/proc/self/fd/{opened.fileno()}'],'TRUE',[],'api')]
    base=Path(root or os.getenv('GUANMAI_SNAPSHOT_ROOT') or _root(None).parent/'snapshots')
    result=[]
    for day in days:
        path=base/day/(name+'.parquet')
        if path.is_file():
            result.extend(dict(row,day=day) for row in _rows([path],'TRUE',[],'api'))
    return result
