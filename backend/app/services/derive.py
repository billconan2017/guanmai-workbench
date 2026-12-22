"""v9 A段：DuckDB 派生层。原始层只读，派生层可整体删除重建。

目录（与 chart_bars 平级）：
  warehouse/derived/kline/{period}/{date=YYYY-MM-DD}/part.parquet
  warehouse/derived/market_snapshot/{date}.json
  warehouse/derived/breadth/{date}.json
  warehouse/derived/manifest.json

口径写死（v9 二节）：
- open=first(open) high=max(high) low=min(low) close=last(close)
  volume=sum(volume_lots) amount=sum(amount_yuan)，按 time 排序；
- bar 时间戳取桶起点（原始层 time 是右标签/收盘标，桶起点=右标签-周期）；
- 只用 quality='ok' 分钟：原始 parquet 只收厂商 ok 行（chart_quality.status），
  PG wb_market_minute 仅 quality='ok' 参与；repeat/backfill/invalid 一律排除；
- 不足整桶的尾 bar 照常生成，partial=true；
- 某 symbol 当日 ok 分钟 < 应有交易分钟 50% → degraded=true；
- 幂等：排序键固定 (symbol,ts)，源指纹不变则跳过重写。

复权口径：派生层分钟价格 = 不复权原始价（1m 源即 cq='n'，adjust='n'）；
1d 无原始 parquet、PG daily_kline/stock_daily_kline 均空（实测），唯一本地
日线源 = warehouse/daily_unified.sqlite3 的 series 表（厂商 kline_vip_history，
前复权 adjustment='f'）。1d 只读复制当日 bar，adjust 取源 adjustment 列，
禁止查询时现算前复权。

桶口径（已对原生逐 bar 证伪修正）：ts=桶起点，桶归属 (B, B+n] 右标签；
5m 每日 48 桶与原生 5m 根数一致。原始 1m 分区缺 09:30 竞价分钟时，派生
首桶量额不含竞价（原生首桶含），manifest 记 auction_coverage 逐股覆盖率
（有竞价股数/总股数/缺失清单），不造数、不静默。
"""
from __future__ import annotations

import fcntl
import hashlib
import tempfile
from contextlib import contextmanager
from functools import lru_cache
import json
import logging
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from app.services import derive_inputs

from app.market_hours import time_grid
from app.services.data_evidence import SH

log = logging.getLogger(__name__)

WAREHOUSE = Path(os.environ.get('GUANMAI_CHART_ROOT') or
                 Path.home() / '.local/share/guanmai/warehouse/chart_bars')
DERIVED = WAREHOUSE.parent / 'derived'
PERIODS = ('5m', '15m', '30m', '60m', '1d')
INTERVAL = {'5m': 5, '15m': 15, '30m': 30, '60m': 60}
# 60m 桶边界是交易时段边界（10:30/11:30/14:00/15:00），不是自然小时。
HOUR_ENDS = ('10:30', '11:30', '14:00', '15:00')
EXPECTED_1M = len(time_grid(1))  # 241（含 09:30 竞价分钟）

SCHEMA = pa.schema([
    ('symbol', pa.string()), ('ts', pa.string()), ('date', pa.string()),
    ('period', pa.string()), ('open', pa.float64()), ('high', pa.float64()),
    ('low', pa.float64()), ('close', pa.float64()),
    ('volume', pa.float64()), ('amount', pa.float64()),
    ('bars', pa.int32()), ('partial', pa.bool_()), ('degraded', pa.bool_()),
    ('src', pa.string()), ('adjust', pa.string()),
    ('volume_incomplete', pa.bool_()), ('amount_incomplete', pa.bool_()),
])


def code_version() -> str:
    try:
        repo = Path(__file__).resolve().parents[2]
        return subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=repo,
                              capture_output=True, text=True, timeout=10).stdout.strip() or 'unknown'
    except Exception:
        return 'unknown'


def _partition(day: str) -> Path:
    return WAREHOUSE / f'date={day}'


def _source_fingerprint(day: str) -> str:
    """源分区指纹：全部 1m/5m 文件的 (name,size,mtime_ns) 排序哈希。"""
    part = _partition(day)
    items = []
    if part.is_dir():
        for p in sorted(part.glob('*.parquet')):
            if p.name.endswith(('-1m.parquet', '-5m.parquet')):
                st = p.stat()
                items.append(f'{p.name}:{st.st_size}:{st.st_mtime_ns}')
    packed = part/'packed/1m.parquet'
    if packed.is_file():
        stat = packed.stat()
        items.append(f'packed/1m:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}')
    for name in ('turnover','rechecked'):
        path=packed.with_name(name+'.parquet')
        if path.is_file():
            stat=path.stat()
            items.append(f'{name}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}')
    items.extend((str(derive_inputs.VERSION),derive_inputs.overlay_version(day,DERIVED)))
    return hashlib.md5('|'.join(items).encode()).hexdigest()


def _daily_fingerprint() -> str:
    db = WAREHOUSE.parent / 'daily_unified.sqlite3'
    if db.exists():
        st = db.stat()
        try:
            wal = db.with_name(db.name+'-wal').stat()
            suffix = f':{wal.st_size}:{wal.st_mtime_ns}' if wal.st_size else ''
        except FileNotFoundError:
            suffix = ''
        return f'd2:{st.st_size}:{st.st_mtime_ns}{suffix}'
    return ''


def _manifest() -> dict:
    p = DERIVED / 'manifest.json'
    if p.exists():
        try:
            return json.loads(p.read_text())
        except (ValueError, OSError):
            log.warning('manifest 损坏，重建')
    return {'version': 1, 'days': {}}


def _save_manifest(m: dict) -> None:
    DERIVED.mkdir(parents=True, exist_ok=True)
    tmp = DERIVED / 'manifest.json.tmp'
    tmp.write_text(json.dumps(m, ensure_ascii=False, sort_keys=True))
    tmp.replace(DERIVED / 'manifest.json')


def _write_parquet(table: pa.Table, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    pq.write_table(table, tmp, compression='zstd',row_group_size=8192)
    tmp.replace(path)


def rebuild_day(day: str, periods=PERIODS, *, force=False, pg_conn=None) -> dict:
    """按日互斥，跨日构建只在更新 manifest 时互斥。"""
    if (datetime.strptime(day, '%Y-%m-%d').date().isoformat()!=day
            or not periods or not set(periods)<=set(PERIODS)):
        raise ValueError('无效交易日期或周期')
    with _lock('build-'+day):
        return _build(day,periods,force,pg_conn)


def _rebuild_intraday(con, glob_1m, day, period, ok_counts):
    derive_inputs.load(con, Path(glob_1m).parent, day, DERIVED,
                       bool(derive_inputs.overlay_version(day,DERIVED)), ok_counts)
    return derive_inputs.aggregate(con,day,period,INTERVAL[period],SCHEMA)


def _build(day,periods,force,pg_conn):
    t0 = time.monotonic()
    part = _partition(day)
    if not part.is_dir():
        raise FileNotFoundError(f'原始分区不存在: {part}')
    fingerprint = _source_fingerprint(day)
    ok_counts={}
    if pg_conn is not None and any(p!='1d' for p in periods):
        with pg_conn.cursor() as cur:
            cur.execute("SELECT code,count(*) FROM wb_market_minute WHERE trade_date=%s AND quality='ok' GROUP BY code ORDER BY code", (day,))
            ok_counts=dict(cur.fetchall())
        if ok_counts:
            fingerprint=hashlib.md5((fingerprint+json.dumps(ok_counts)).encode()).hexdigest()
    manifest = _manifest()
    day_entry = manifest['days'].get(day, {})
    summary: dict = {'day': day, 'fingerprint': fingerprint, 'periods': {}}
    con = duckdb.connect(config={'threads':6,'memory_limit':'1400MB'})
    try:
        auction = None
        metrics = {}
        for period in periods:
            out = DERIVED / 'kline' / period / f'date={day}' / 'part.parquet'
            fp = _daily_fingerprint() if period == '1d' else fingerprint
            prior = day_entry.get(period, {})
            if (not force and out.exists()
                    and prior.get('source_fingerprint') == fp):
                summary['periods'][period] = {**prior, 'skipped': True}
                continue
            if period == '1d':
                rows = _rebuild_1d(part, day)
            else:
                if auction is None:
                    auction, metrics = derive_inputs.load(con,part,day,DERIVED,
                        bool(derive_inputs.overlay_version(day,DERIVED)),ok_counts)
                rows = derive_inputs.aggregate(con,day,period,INTERVAL[period],SCHEMA)
            _write_parquet(rows, out)
            info = {'rows': rows.num_rows, 'skipped': False,
                    'degraded': int(rows.column('degraded').to_pylist().count(True)),
                    'partial': int(rows.column('partial').to_pylist().count(True)),
                    'source_fingerprint': fp,
                    'built_at': datetime.now(SH).isoformat(),
                    'code_version': code_version()}
            if period != '1d':
                info.update(metrics)
                info['auction_coverage'] = auction
                info['bucket_label'] = 'start'  # ts=桶起点；原生右标签=ts+period
            summary['periods'][period] = info
            day_entry[period] = info
        with _lock('manifest'):
            manifest=_manifest()
            manifest['days'][day]=day_entry
            _save_manifest(manifest)
    finally:
        con.close()
    if '5m' in periods and (part/'packed/1m.parquet').is_file():
        _refresh_archive_snapshot(day, day_entry)
    summary['elapsed_s'] = round(time.monotonic() - t0, 2)
    return summary


@lru_cache(maxsize=1)
def _daily_rows(db, fingerprint):
    """Decode daily history once per SQLite revision, not once per partition."""
    import sqlite3
    by_day={}
    if db.is_file():
        conn=sqlite3.connect(db.resolve().as_uri()+'?mode=ro', uri=True)
        try:
            for code,adj,api,payload in conn.execute(
                    "SELECT code,adjustment,endpoint,payload FROM series ORDER BY code"):
                try:
                    items=json.loads(payload)
                except (ValueError,TypeError):
                    continue
                if not isinstance(items,list):
                    continue
                for bar in items:
                    if not isinstance(bar,dict) or not isinstance(bar.get('t'),str):
                        continue
                    o,h,l,c=(bar.get(k) for k in ('o','h','l','c'))
                    if None in (o,h,l,c):
                        continue
                    day=bar['t']
                    by_day.setdefault(day,[]).append((code,f'{day} 15:00:00',o,h,l,c,
                        bar.get('v'),bar.get('a'),api or 'kline_vip_history', adj or 'unknown'))
        finally:
            conn.close()
    return by_day


def _rebuild_1d(part: Path, day: str) -> pa.Table:
    db=WAREHOUSE.parent / 'daily_unified.sqlite3'
    rows=list(_daily_rows(db,_daily_fingerprint()).get(day,()))
    rows.sort(key=lambda r: (r[0], r[1]))
    n = len(rows)
    arrays = {
        'symbol': [r[0] for r in rows], 'ts': [r[1] for r in rows],
        'date': [day] * n, 'period': ['1d'] * n,
        'open': [r[2] for r in rows], 'high': [r[3] for r in rows],
        'low': [r[4] for r in rows], 'close': [r[5] for r in rows],
        'volume': [r[6] for r in rows], 'amount': [r[7] for r in rows],
        'bars': [1] * n, 'partial': [False] * n, 'degraded': [False] * n,
        'src': [r[8] for r in rows], 'adjust': [r[9] for r in rows],
        'volume_incomplete':[r[6] is None for r in rows],'amount_incomplete':[r[7] is None for r in rows],
    }
    return pa.table(arrays, schema=SCHEMA)


def rebuild_range(start: str, end: str, periods=PERIODS, *, force: bool = False,
                  pg_conn=None) -> dict:
    """断点续跑：单日失败记录后继续，末尾汇总失败清单。"""
    d0 = datetime.strptime(start, '%Y-%m-%d').date()
    d1 = datetime.strptime(end, '%Y-%m-%d').date()
    days = []
    d = d0
    while d <= d1:
        if _partition(d.isoformat()).is_dir():
            days.append(d.isoformat())
        d += timedelta(days=1)
    ok, failed = [], []
    t0 = time.monotonic()
    for day in days:
        try:
            s = rebuild_day(day, periods, force=force, pg_conn=pg_conn)
            ok.append(s)
            log.info('derive %s rows=%s elapsed=%ss', day,
                     {p: v['rows'] for p, v in s['periods'].items()}, s['elapsed_s'])
        except Exception as exc:
            failed.append({'day': day, 'error': str(exc)})
            log.warning('derive %s failed: %s', day, exc)
    return {'days_total': len(days), 'ok': len(ok), 'failed': failed,
            'elapsed_s': round(time.monotonic() - t0, 2),
            'rows_by_day': {s['day']: {p: v['rows'] for p, v in s['periods'].items()}
                            for s in ok}}


def read_bars(day: str, period: str, symbol: str | None = None) -> list[dict]:
    """本地读取 API 唯一出口之一：读派生 parquet；不存在返回 None（调用方现算兜底）。"""
    p = DERIVED / 'kline' / period / f'date={day}' / 'part.parquet'
    if not p.exists():
        return None
    return pq.read_table(p, partitioning=None, filters=[('symbol','=',symbol)] if symbol else None).to_pylist()


def ensure_day(day: str, period: str, *, pg_conn=None) -> list[dict]:
    """分区不存在 → DuckDB 现算兜底并落盘（C 段调用）。"""
    rows = read_bars(day, period)
    if rows is not None:
        return rows
    rebuild_day(day, (period,), pg_conn=pg_conn)
    return read_bars(day, period) or []


@contextmanager
def _lock(name):
    root = DERIVED / "_locks"
    root.mkdir(parents=True, exist_ok=True)
    with (root / name).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
        json.dump(payload, f, ensure_ascii=False, sort_keys=True, default=str)
    Path(f.name).replace(path)


def finalize_day(day: str, ev: dict, mood: dict) -> dict:
    """15:45 review 末尾挂接：rebuild_day + market_snapshot + breadth JSON。

    复用现有宽度/情绪/板块计算结果（mood=market_mood.summarize 输出），
    不重算业务口径。失败由调用方单独记日志，不影响既有收件。
    breadth 用 breadth.py 唯一权威口径（I 段），mood 的 up/down 与其同源。
    """
    summary = rebuild_day(day)
    result = write_day_jsons(day, ev, mood)
    return {'derive': summary, 'breadth': result['breadth']}


def breadth_svc_from_evidence(ev: dict, day: str) -> dict:
    from app.services import breadth as breadth_svc
    return breadth_svc.from_evidence(ev, day)


def snapshot_json(day: str, ev: dict, mood: dict) -> dict:
    """收盘全景快照 JSON（不触发 rebuild，供历史日补写/CLI 复用）。"""
    from app.services.breadth import _iso_sh
    snap_item = ev.get('market_snapshot_all', {})
    periods = _manifest().get('days', {}).get(day, {}) or {}
    periods = periods.get('periods', periods)
    coverage = (periods.get('5m') or {}).get('verified_symbols')
    degraded = coverage is None or coverage < 5000
    return {
        'day': day, 'built_at': datetime.now(SH).isoformat(),
        'as_of': _iso_sh(snap_item.get('fetched_at')),
        'src_chain': ['liangmai:market_snapshot_all', 'wb_evidence'],
        'mood': mood,
        'snapshot_status': snap_item.get('status', 'missing'),
        'snapshot_payload_rows': len(snap_item.get('payload') or [])
            if isinstance(snap_item.get('payload'), list) else None,
        'derive': periods, 'degraded': degraded, 'verified_1m_symbols': coverage,
        'review_eligible': not degraded and bool(mood.get('sample')),
        'coverage_note': '原生分钟覆盖未达标，仅供看图' if degraded else '原生分钟覆盖达标',
    }


def _refresh_archive_snapshot(day, periods):
    """Keep original quote/mood times untouched. Archive coverage is display-only."""
    with _lock('snapshot-' + day):
        doc = read_json('market_snapshot', day)
        if not doc or doc.get('day') != day or doc.get('derive') == periods:
            return
        n = periods['5m'].get('verified_symbols', 0)
        doc.update(derive=periods, verified_1m_symbols=n, degraded=n<5000,
                   review_eligible=n>=5000 and bool((doc.get('mood') or {}).get('sample')),
                   archive_only=True, coverage_note='含盘后补录，仅供复盘，不证明盘中可见')
        _write_json(DERIVED / 'market_snapshot' / f'{day}.json', doc)


def write_day_jsons(day: str, ev: dict, mood: dict) -> dict:
    """只写 market_snapshot + breadth 两份 JSON（不重建 parquet）。

    用于历史日补写（I 段 3 日宽度抽查）：ev 来自 wb_evidence，mood 来自
    market_mood.summarize；派生段落引用 manifest 既有记录，没有则为空 dict。
    """
    snapshot = snapshot_json(day, ev, mood)
    b = breadth_svc_from_evidence(ev, day)
    from app.services.data_evidence import quote_time
    with _lock('snapshot-' + day):
        prior = read_json('breadth', day) or {}
        old_time, new_time = quote_time(prior.get('as_of')), quote_time(b.get('as_of'))
        keep = prior.get('pool_total') and (not b.get('pool_total') or
                (old_time and (not new_time or new_time < old_time)))
        if keep:
            saved = read_json('market_snapshot', day)
            if saved:
                snapshot = {**snapshot, **{k: saved[k] for k in ('mood','as_of','src_chain',
                            'snapshot_status','snapshot_payload_rows') if k in saved}}
            b = prior
        if not keep or saved:
            _write_json(DERIVED / 'market_snapshot' / f'{day}.json', snapshot)
        if not keep:
            _write_json(DERIVED / 'breadth' / f'{day}.json', b)
    return {'market_snapshot': snapshot, 'breadth': b, 'retained': bool(keep)}


def read_json(kind: str, day: str):
    """本地读取出口：market_snapshot / breadth / classify。缺失返回 None。"""
    p = DERIVED / kind / f'{day}.json'
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (ValueError, OSError):
        return None