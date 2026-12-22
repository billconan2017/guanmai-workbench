"""柚子实时接口的语义层：归一字段、生成摘要、按需归档。

数据源优先级：量脉仍是主源；柚子这些接口用于量脉没有的维度（全市场 09:25 竞价
快照、同花顺板块 K 线、1 分钟资金分时、全市场分单资金、涨跌停/炸板池）。所有
返回都带 `source: 'youzi'`，不与量脉字段混口径。
"""
import asyncio
import logging
from collections import Counter
from contextlib import asynccontextmanager
import fcntl
from math import isfinite
import os
from pathlib import Path
import time
from datetime import datetime

from sqlalchemy import text

from app.database import engine
from app.services import classify
from app.services.data_evidence import SH, quote_time
from app.youzi.client import call_retry, youzi

AUCTION_PATH = '/stock_data_daily_real_0925v1/'
SECTOR_KLINE_PATH = '/api_bk_kline_th/'
FUND_1MIN_PATH = '/api_stock_fund_1min_dc/'
REALTIME_DAILY_PATH = '/api_stock_realtime_daily_all_dc/'
LIMIT_PATH = '/api_stock_zdt_real_dc/'
INDUSTRY_FUND_PATH = '/api_industry_fund_daily_th/'
CONCEPT_FUND_PATH = '/api_concept_fund_daily_th/'

_industry_map_cache = {'at': 0.0, 'map': {}, 'day': None}
INDUSTRY_MAP_TTL = 3600

# 柚子字段 → 统一英文键（只做同义映射，值保持源单位：价格元、量手/股按源）
AUCTION_FIELDS = {
    'code': 'code', 'name': 'name', '最新价': 'price', '涨跌幅': 'pct', '成交量': 'volume',
    '成交额': 'amount', '最高': 'high', '最低': 'low', '今开': 'open', '昨收': 'prev_close',
    '量比': 'volume_ratio', '换手率': 'turnover_rate', '涨速': 'speed', '5分钟涨跌': 'chg5',
    'uptime': 'uptime', '买1量': 'bid1_volume', '买2量': 'bid2_volume',
    '卖1量': 'ask1_volume', '卖2量': 'ask2_volume', '行业1': 'industry1', '行业2': 'industry2',
}


def _num(value):
    if value is None or value == '':
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n else None


def _rename(row, mapping):
    out = {}
    for src, dst in mapping.items():
        if src in row:
            out[dst] = row[src]
    return out


def normalize_auction(rows):
    """全市场 09:25 竞价快照 → 统一键；pct/price 等转数值，其余原样。"""
    out = []
    for r in rows or []:
        item = _rename(r, AUCTION_FIELDS)
        for k in ('price', 'pct', 'volume', 'amount', 'high', 'low', 'open', 'prev_close',
                  'volume_ratio', 'turnover_rate', 'speed', 'chg5'):
            if k in item:
                item[k] = _num(item[k])
        item['code'] = str(item.get('code') or '').strip()
        item['name'] = str(item.get('name') or '').strip()
        out.append(item)
    return out


def auction_summary(rows, day=None) -> dict:
    """竞价广度：涨/跌/平家数、中位涨幅、涨幅≥9.8% 家数、总成交额、快照时间与行业分布。

    v9 I段：家数改调 breadth.from_rows（全站唯一权威口径，含北交所、剔停牌/无涨幅），
    不再自算 up/down/flat。day 缺省时从 uptime 推导（竞价属当日）。
    """
    if day is None:
        stamp0 = next((str(r.get('uptime') or '') for r in rows if r.get('uptime')), '')
        day = stamp0[:10] or None
    return _auction_summary(classify.annotate(rows, day), day)


def _auction_summary(rows, day):
    from statistics import median
    from app.services import breadth as breadth_svc

    uptimes = sorted({str(r.get('uptime') or '') for r in rows if r.get('uptime')})
    bw = breadth_svc.from_rows(rows, day, as_of=uptimes[-1] if uptimes else None)
    pcts = [r['pct'] for r in rows if r.get('pct') is not None]
    amounts = [r['amount'] for r in rows if r.get('amount') is not None]
    strong = sum(1 for p in pcts if p >= 9.8)
    weak = sum(1 for p in pcts if p <= -9.8)
    industries = {}
    sources = Counter()
    times = []
    for r in rows:
        industries.setdefault(r['board'], []).append(r)
        sources[r['board_src']] += 1
        if r.get('board_as_of'):
            times.append(r['board_as_of'])
    industry_rank = []
    for name, items in industries.items():
        bucket = breadth_svc.from_rows(items, day)
        values = [r['pct'] for r in items if r.get('pct') is not None and (r.get('price') or 0) > 0]
        industry_rank.append(dict(name=name, count=len(items), up=bucket['up'],
            sample=bucket['pool_total'], up_pct=bucket['pct_up'],
            source_counts=dict(Counter(r['board_src'] for r in items)),
            median_pct=round(median(values), 3) if values else None))
    industry_rank.sort(key=lambda x: -(x['median_pct'] if x['median_pct'] is not None else -999))

    def top(key):
        ordered = sorted((r for r in rows if r.get(key) is not None), key=lambda r: -r[key])
        return [{k:r.get(k) for k in ('code','name','pct','amount','volume_ratio','board',
                                       'board_code','board_src','board_as_of','reference_only')}
                for r in ordered[:10]]

    return dict(count=len(rows), up=bw['up'], down=bw['down'], flat=bw['flat'],
                pool_total=bw['pool_total'], as_of=bw['as_of'], breadth_caliber=bw['caliber'],
                breadth_exclusions=bw['exclusions'],
                median_pct=round(median(pcts), 3) if pcts else None,
                strong=strong, weak=weak,
                amount_total=round(sum(amounts), 2) if amounts else None,
                uptime=uptimes[-1] if uptimes else None,
                industries=industry_rank, industry_counts=dict(sources),
                industry_as_of=max(times, default=None), industry_reference_only=True,
                top_amount=top('amount'), top_ratio=top('volume_ratio'), top_change=top('pct'))


def _auction_view(rows, day, received=None):
    """Decorate a copy only. A previous archive may have a valid I breadth
    summary but a pre-G industry1 breakdown, so never reuse those buckets."""
    valid = [r for r in rows if isinstance(r,dict) and r.get('code') and
             (not r.get('uptime') or ((t:=quote_time(r['uptime'])) and t.date().isoformat()==day))]
    if not valid:
        return dict(ok=False, day=day, status="missing", source="youzi", source_api="youzi_auction_snapshot",
                    as_of=None, src_chain=["youzi"], reason="该日没有可核对的竞价记录", rows=[], summary=None)
    decorated = classify.annotate(valid, day)
    summary = _auction_summary(decorated, day)
    chain = list(dict.fromkeys(["youzi", *(k for k in summary['industry_counts'] if k != 'unclassified')]))
    return dict(ok=True, day=day, status='ready', source='youzi', source_api='youzi_auction_snapshot',
                uptime=summary['uptime'], as_of=summary['as_of'], src_chain=chain,
                fetched_at=received.isoformat() if received else None, rows=decorated, summary=summary,
                note='竞价取柚子归档。行业参考同花顺二级目录及标注的补录来源，不参与评分。')


async def auction_snapshot(day=None, refresh=False):
    """全市场 09:25 竞价快照。day 缺省为今天；成功结果按日归档到 wb_evidence。"""
    day = day or datetime.now(SH).date().isoformat()
    if refresh and day == datetime.now(SH).date().isoformat():
        result = await youzi.call(AUCTION_PATH, {'date': day, 'mergethsind': '1'}, timeout=45)
        if not result['ok']:
            return {'ok': False, 'source': 'youzi', 'day': day, 'api': 'youzi_auction_snapshot',
                    'status': 'error', 'code': result['code'], 'reason': result['msg'],
                    'rows': [], 'summary': None}
        rows = normalize_auction(result['data'])
        received = datetime.now(SH)
        if not rows or any(not (t := quote_time(row.get('uptime'))) or t > received
                           or t.date().isoformat() != day or not row['code'] for row in rows):
            return dict(ok=False, source='youzi', day=day, status='missing',
                        reason='竞价时间或代码未核实，等待重采', rows=[], summary=None)
        body = await asyncio.to_thread(_auction_view, rows, day, received)
        if body['ok'] and len(body['rows']) == len(rows):
            from app.services import workbench as wb
            saved = await wb.save_evidence('youzi_auction_snapshot', day, {
                'ok': True, 'data': {'uptime': body['uptime'], 'summary': body['summary'], 'rows': rows}})
            if saved and saved.get('status')=='ready':
                return body
        return dict(ok=False, source='youzi', day=day, status='missing',
                    reason='竞价尚未成功归档，等待重采', rows=[], summary=None)
    # 读路径：先看归档；没有则给明确缺失原因，不自动打上游。
    async with engine.connect() as c:
        rec = (await c.execute(text("""SELECT status, payload, fetched_at FROM wb_evidence
            WHERE trade_date=:d AND api='youzi_auction_snapshot'"""), {'d': day})).mappings().first()
    if not rec or rec['status'] not in ('ready', 'local') or not isinstance(rec['payload'], dict):
        return {'ok': False, 'source': 'youzi', 'day': day, 'api': 'youzi_auction_snapshot',
                'status': 'missing', 'reason': '该日尚未采集全市场竞价快照（采集后按日归档）',
                'rows': [], 'summary': None, 'as_of': None, 'src_chain':['youzi']}
    return await asyncio.to_thread(_auction_view, rec['payload'].get('rows') or [], day, rec['fetched_at'])


def normalize_sector_kline(rows, prev_close=None):
    """同花顺板块 K 线 → {t, open, high, low, close, volume, amount}；按 t 升序。"""
    out = []
    for r in rows or []:
        t = str(r.get('日期') or '').strip()
        close = _num(r.get('收盘价'))
        if not t or close is None:
            continue
        out.append({'t': t, 'code': str(r.get('代码') or ''), 'open': _num(r.get('开盘价')),
                    'high': _num(r.get('最高价')), 'low': _num(r.get('最低价')), 'close': close,
                    'volume': _num(r.get('成交量')), 'amount': _num(r.get('成交额')),
                    'prev_close': _num(r.get('前收盘价'))})
    out.sort(key=lambda x: x['t'])
    if prev_close is not None:
        for item in out:
            item['pct'] = round((item['close'] / prev_close - 1) * 100, 3) if prev_close else None
    return out


async def sector_kline(code, period='1d', days=10, adjust='0'):
    code = str(code or '').strip()
    if not code:
        return {'ok': False, 'source': 'youzi', 'status': 'missing', 'reason': '缺少板块代码', 'rows': []}
    params = {'codes': code, 'period': str(period), 'days': str(int(days)), 'adjust': str(adjust)}
    # 分钟级板块K线上游偶发 500「查询错误」（同参数重试即成功），分时/分钟周期重试 3 次；失败结果不进缓存
    attempts = 1 if str(period) == '1d' else 3
    result = await youzi.call(SECTOR_KLINE_PATH, params, method='POST', timeout=45, ttl=5)
    for attempt in range(1, attempts):
        if result['ok']:
            break
        await asyncio.sleep(0.8 * attempt)
        result = await youzi.call(SECTOR_KLINE_PATH, params, method='POST', timeout=45, ttl=5)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'rows': [], 'attempts': attempts}
    rows = normalize_sector_kline(result['data'])
    return {'ok': True, 'source': 'youzi', 'code': code, 'period': str(period), 'status': 'ready',
            'rows': rows, 'count': len(rows)}


FUND_1MIN_ARCHIVE_API = 'youzi_fund_1min'


# HTTP, the collector and the temporary relay must serialize read/merge/publish,
# never network I/O. A stable inode is required across service handovers.
_fund_write = asyncio.Lock()


def _health_dir(*, create=True):
    path = Path(os.getenv('GUANMAI_STATE') or Path.home()/'.local/share/guanmai')/'health'
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


@asynccontextmanager
async def _fund_publish_lock():
    async with _fund_write:
        with (_health_dir()/'youzi-fund-archive.lock').open('a') as lock:
            async with asyncio.timeout(10):
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(.05)
            yield


async def _read_fund_1min_archive(day):
    async with engine.connect() as c:
        rec = (await c.execute(text("""SELECT status, payload FROM wb_evidence
            WHERE trade_date=:d AND api=:api"""), {'d': day, 'api': FUND_1MIN_ARCHIVE_API})).mappings().first()
    if not rec or rec['status'] not in ('ready','local'):
        return None
    if not isinstance(rec['payload'], dict) or not isinstance(rec['payload'].get('series'), dict):
        raise ValueError('invalid funding archive')
    return rec['payload']['series']


def _merge_fund_rows(old, incoming):
    # Union the minute keys. A shorter response or an empty field cannot erase a prior value.
    merged = {}
    for item in (*old, *incoming):
        t = item['t']
        row = merged.setdefault(t, {})
        row.update({k:v for k,v in item.items() if k!='main_delta' and (v is not None or k not in row)})
    series = [merged[t] for t in sorted(merged)]
    for prev,row in zip(series,series[1:]):
        first, second = quote_time(prev['t']), quote_time(row['t'])
        if first and second and prev.get('main') is not None and row.get('main') is not None:
            if (second-first).total_seconds()==60 or (first.strftime('%H:%M'),second.strftime('%H:%M'))==('11:30','13:01'):
                row['main_delta'] = round(row['main']-prev['main'],2)
    return series


async def _write_fund_1min_archive(day, series):
    from app.services import workbench as wb
    async with _fund_publish_lock():
        existing = await _read_fund_1min_archive(day) or {}
        merged = dict(existing)
        for code, items in series.items():
            merged[code] = _merge_fund_rows(existing.get(code, []), items)
        if merged != existing:
            saved = await wb.save_evidence(FUND_1MIN_ARCHIVE_API, day, {
                'ok': True, 'data': {'series': merged, 'source_date': day}, 'msg': ''})
            if not saved or saved.get('status') != 'ready':
                raise ValueError('funding archive failed')


def _fund_row_valid(row, day, now):
    stamp = quote_time(row.get('t'))
    return (stamp is not None and row.get('date') == stamp.date().isoformat() == day
            and stamp <= now and ('09:30' <= stamp.strftime('%H:%M') <= '11:30'
                                   or '13:00' <= stamp.strftime('%H:%M') <= '15:00')
            and isinstance(row.get('main'), (int, float)) and isfinite(row['main']))


def funding_window(series, codes, now):
    # Source time, not the receipt of another stock in the merged day archive.
    until = now
    if '11:30' <= now.strftime('%H:%M') < '13:01':
        until = now.replace(hour=11, minute=30, second=0, microsecond=0)
    elif now.hour >= 15:
        until = now.replace(hour=15, minute=0, second=0, microsecond=0)
    stamps = {code: rows[-1]['t'] for code, rows in series.items() if rows}
    fresh = [c for c,t in stamps.items() if (at:=quote_time(t)) and 0 <= (until-at).total_seconds() <= 120]
    return dict(as_of=min(stamps.values(), default=None), source_times=stamps,
                fresh_codes=sorted(fresh), stale=len(fresh) != len(set(codes)))


async def local_fund_1min(codes, now):
    day = now.date().isoformat()
    archive = await _read_fund_1min_archive(day) or {}
    picked = {}
    for code in codes:
        rows = [r for r in archive.get(code, []) if _fund_row_valid(r, day, now)]
        if rows:
            picked[code] = _merge_fund_rows([], rows)
    if not picked:
        return None
    window = funding_window(picked, codes, now)
    return dict(ok=True, source='youzi', status='partial' if window['stale'] else 'ready',
                archived=True, cached=True, day=day, source_date=day, fetched_live=False,
                series=picked, codes=sorted(picked), unit='元', **window)


async def fund_1min(codes, day=None, *, scheduled=False):
    """个股 1 分钟资金分时（源字段是当日累计值，差分后的增量另给 deltas）。

    源接口只有当日：当日打上游并把结果按代码合并归档（youzi_fund_1min），
    指定历史日期只读归档。
    """
    codes = list(dict.fromkeys(c for c in (codes or []) if c))[:20]
    if not codes:
        return {'ok': False, 'source': 'youzi', 'status': 'missing', 'reason': '缺少股票代码', 'codes': []}
    today = datetime.now(SH).date().isoformat()
    if day and day != today:
        archived = await _read_fund_1min_archive(day) or {}
        picked = {c: rows for c, rows in archived.items() if c in codes and rows}
        if not picked:
            return {'ok': False, 'source': 'youzi', 'status': 'missing', 'codes': [],
                    'reason': f'没有 {day} 的柚子 1 分钟资金归档（该接口只有当日数据，需盘中查看时归档）'}
        return {'ok': True, 'source': 'youzi', 'status': 'ready', 'day': day, 'cached': True,
                'codes': sorted(picked), 'series': picked, 'unit': '元',
                'note': '源值为当日累计净流入；main_delta 为相邻分钟的增量（元）。读本地归档。'}
    result = await call_retry(FUND_1MIN_PATH, {'codes': '|'.join(codes)}, method='POST',
                              timeout=20 if scheduled else 45, attempts=1 if scheduled else 3)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'codes': []}
    grouped = {}
    for r in result['data'] or []:
        code = str(r.get('代码') or '').strip()
        t = str(r.get('时间') or '').strip()
        if code not in codes or not t:
            continue
        grouped.setdefault(code, []).append({
            't': t, 'date': str(r.get('日期') or ''),
            'main': _num(r.get('主力净流入')), 'small': _num(r.get('小单净流入')),
            'mid': _num(r.get('中单净流入')), 'large': _num(r.get('大单净流入')),
            'super': _num(r.get('超大单净流入')),
        })
    received = datetime.now(SH)
    out = {}
    rejected = 0
    for code, rows in grouped.items():
        valid = [r for r in rows if _fund_row_valid(r, today, received)]
        rejected += len(rows)-len(valid)
        if valid:
            out[code] = _merge_fund_rows([],valid)
    archived = False
    if out and not scheduled:  # the sweep publishes all batches together
        try:
            await _write_fund_1min_archive(today, out)
            archived = True
        except Exception as exc:
            logging.getLogger(__name__).warning('柚子分钟资金未落库 %s (%s)',today,type(exc).__name__)
    if not out:
        # Retain a dated previous session for inspection only. Never give it today's label.
        dates = {r['date'] for rows in grouped.values() for r in rows}
        if not scheduled and len(dates)==1 and (prior:=next(iter(dates))) and prior<today and all(
                _fund_row_valid(r, prior, received)
                for rows in grouped.values() for r in rows):
            return dict(ok=True,source='youzi',status='partial',day=prior,source_date=prior,archived=False,
                        stale=True,as_of=max(r['t'] for rows in grouped.values() for r in rows),
                        codes=sorted(grouped),series={k:_merge_fund_rows([],v) for k,v in grouped.items()},
                        unit='元',reason='仅有上一期资金，非当日')
        return dict(ok=False,source='youzi',status='missing',day=today,archived=False,codes=[],
                    series={},reason='暂无可核实的当日资金')
    return dict(ok=True,source='youzi',day=today,source_date=today,archived=archived,
                status='ready' if len(out)==len(codes) and not rejected else 'partial',
                codes=sorted(out),series=out,unit='元',rejected=rejected,**funding_window(out,codes,received),
                note='源值为当日累计净流入；main_delta 为相邻分钟的增量（元）。')


async def limit_pool(kind='zt', date=None, current='1'):
    kind = str(kind or 'zt')
    if kind not in ('zt', 'dt', 'zb'):
        return {'ok': False, 'source': 'youzi', 'status': 'missing', 'reason': 'type 只能是 zt/dt/zb', 'rows': []}
    params = {'type': kind, 'current': str(current)}
    if date:
        params['date'] = date
    result = await youzi.call(LIMIT_PATH, params, timeout=45, ttl=5)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'rows': []}
    rows = []
    for r in result['data'] or []:
        item = dict(r)
        for k in ('涨跌幅', '最新价', '成交额', '换手率', '封板资金', '封单资金', '炸板次数', '开板次数',
                  '连板数', '连续跌停', '流通市值', '总市值', '板上成交额', '涨停价'):
            if k in item:
                item[k] = _num(item[k])
        rows.append(item)
    return {'ok': True, 'source': 'youzi', 'status': 'ready', 'kind': kind, 'rows': rows, 'count': len(rows),
            'note': '柚子涨跌停实时（不含 ST）；与量脉 stockpool_* 属不同口径，仅作交叉核验。'}


async def industry_map(force=False):
    """同花顺行业 名称 → 板块代码（881xxx.TI），来自行业资金接口（最新收盘日）。"""
    now = time.monotonic()
    if not force and _industry_map_cache['map'] and now - _industry_map_cache['at'] < INDUSTRY_MAP_TTL:
        return _industry_map_cache['map']
    result = await youzi.call(INDUSTRY_FUND_PATH, {'current': '0'}, timeout=45, ttl=600)
    if not result['ok']:
        return _industry_map_cache['map']
    mapping = {}
    for r in result['data'] or []:
        code = str(r.get('code') or '').strip()
        name = str(r.get('名称') or '').strip()
        if code and name:
            mapping[name] = code.split('.')[0]
    if mapping:
        _industry_map_cache.update(map=mapping, at=now, day=str((result['data'][0] or {}).get('date') or ''))
    return mapping


async def call_industry_fund():
    """同花顺行业列表（name, code 881xxx.TI, 公司家数, 领涨股）。"""
    result = await youzi.call(INDUSTRY_FUND_PATH, {'current': '0'}, timeout=45)
    return result['data'] if result['ok'] else None


async def call_concept_fund():
    """同花顺概念列表（name, code 885xxx.TI, 公司家数, 领涨股）。"""
    result = await youzi.call(CONCEPT_FUND_PATH, {'current': '0'}, timeout=45)
    return result['data'] if result['ok'] else None


# ---------- 全市场实时快照（量脉 market_snapshot_all 的补样本来源） ----------

MARKET_SNAPSHOT_API = 'market_snapshot_youzi'


def normalize_realtime_daily(rows):
    """柚子全市场实时快照 → 与量脉 market_snapshot_all 同形的行（dm/p/pc/v/t/…）。

    只做字段映射，不改单位、不把缺失夹成 0；每行带 src=youzi 便于溯源。
    """
    out = []
    for r in rows or []:
        code = str(r.get('code') or '').strip().split('.')[0]
        if len(code) != 6 or not code.isdigit():
            continue
        out.append({
            'dm': code, 'name': str(r.get('名称') or '').strip(),
            'p': _num(r.get('最新价')), 'pc': _num(r.get('涨跌幅')),
            'v': _num(r.get('成交量')), 'amt': _num(r.get('成交额')),
            'yc': _num(r.get('昨收')), 'o': _num(r.get('开盘价')),
            'h': _num(r.get('最高价')), 'l': _num(r.get('最低价')),
            'hs': _num(r.get('换手率')), 'lb': _num(r.get('量比')),
            't': str(r.get('uptime') or '').strip(), 'src': 'youzi',
        })
    return out


async def realtime_daily_snapshot(day=None, refresh=False, *, not_before=None, fast=False,
                                  min_live_rows=0, receive_before=None):
    """柚子全市场实时快照（api_stock_realtime_daily_all_dc）→ 独立证据 market_snapshot_youzi。

    量脉 market_snapshot_all 502/冷却时给市场闸门补样本用。量脉仍是主源：这份证据单独存放，
    不覆盖量脉快照，也不改写量脉的行内源时间；读路径默认读当日归档，refresh=True 才打上游。
    """
    today = datetime.now(SH).date().isoformat()
    day = day or today
    if day != today:
        return {'ok': False, 'source': 'youzi', 'status': 'missing', 'payload': [],
                'reason': '柚子全市场实时快照只有当日数据，不回溯历史'}
    if not refresh:
        from app.services import workbench as wb
        ev = (await wb.evidence(day)).get(MARKET_SNAPSHOT_API)
        if ev and ev.get('status') == 'ready' and isinstance(ev.get('payload'), list):
            return {'ok': True, 'source': 'youzi', 'status': 'ready', 'cached': True,
                    'payload': ev['payload'], 'count': len(ev['payload']),
                    'fetched_at': ev['fetched_at'].isoformat() if ev.get('fetched_at') else None}
    # Never timestamp a cached response as a new collector receipt.
    result = await call_retry(REALTIME_DAILY_PATH, {}, timeout=8 if fast else 14,
                              attempts=1 if refresh else 3, ttl=0 if refresh else 30)
    received = datetime.now(SH)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'payload': []}
    if receive_before is not None and received >= receive_before:
        return dict(ok=False, source='youzi', status='late', payload=[], reason='补采超过本次实收窗口')
    rows = normalize_realtime_daily(result['data'])
    if not rows:
        return {'ok': True, 'source': 'youzi', 'status': 'empty', 'payload': [], 'count': 0,
                'reason': f'柚子全市场实时快照未返回 {day} 数据'}
    newest = {}
    for row in rows:
        stamp = quote_time(row['t'])
        if (not stamp or stamp.date().isoformat()!=day or stamp > received
                or (not_before and stamp < not_before)):
            continue
        if row['dm'] not in newest or stamp>newest[row['dm']][0]:
            newest[row['dm']] = (stamp,row)
    rows = [row for stamp,row in newest.values()]
    # Optional live catch-up should never demote the current complete market
    # receipt to a small set of updated securities. Only real, unique trading
    # rows can justify publishing this extra packet. No previous quotes mixed in.
    if min_live_rows:
        n = sum(0 <= (received-stamp).total_seconds() <= 90 and
                (r['p'] or 0)>0 and (r['v'] or 0)>0 and (r['amt'] or 0)>0 and r['pc'] is not None
                for stamp, r in newest.values())
        if n < min_live_rows:
            return dict(ok=False,source='youzi',status='insufficient',count=n,payload=[],
                        reason='补采有效样本不足，保留原始实收')
    if not rows:
        return dict(ok=True,source='youzi',status='empty',payload=[],count=0,
                    reason='全市场报价无可核实的当日源时间，不覆盖上次收件')
    from app.services import workbench as wb
    saved=await wb.save_evidence(MARKET_SNAPSHOT_API, day, {'ok': True, 'data': rows, 'msg': ''})
    if saved.get('status')!='ready':
        return dict(ok=False,source='youzi',status='error',payload=[],reason='柚子全市场快照归档未确认')
    return {'ok': True, 'source': 'youzi', 'status': 'ready', 'payload': rows,
            'count': len(rows), 'cached': False, 'fetched_at': received.isoformat()}


def reset():
    _industry_map_cache.update(at=0.0, map={}, day=None)
