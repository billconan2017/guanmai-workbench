"""柚子行情类接口（第三批）：全市场日K、分钟K、盘口、日级资金、要闻、基础目录、交易日表。

数据源优先级仍是量脉主源；这些接口补量脉没有或缺失的维度：
- `/api_stock_kline_daily_th/` 全市场日K，带 high_limit/low_limit/prev_close/is_paused/is_st/factor
  （量脉涨跌停价历史接口只返回旧日期，这是缺口的直接来源）；
- `/api_stock_xmin_today/` 个股与指数分钟行情（1 分钟仅当日，其他周期近 30 个交易日）；
- `/api_stock_bid_ask_tick/` 实时盘口 54 字段（买卖五档 + 五档资金净额 + 涨跌停价）；
- `/api_stock_fund_daily_real_dc/` 全市场日级资金（主力/超大/大/中/小单净额与占比）；
- `/api_ywjh_news_dc/` 要闻（每 10 分钟更新，可回查近一年）；
- `/api_stock_code_name/` 基础信息目录（个股/指数/行业概念等）；
- `/api_trading_days/` 交易日表（含未来排期）。

所有返回都带 `source: 'youzi'`，字段归一但不与量脉同名字段混算。
柚子为月租订阅套餐；仍默认读本地归档或内存缓存，`refresh=1` 才打上游。
"""
import asyncio
import math
import time
from collections import Counter
from datetime import date, datetime

from app.services.data_evidence import SH, quote_time
from app.youzi.client import call_retry, youzi

CODE_NAME_PATH = '/api_stock_code_name/'
TRADING_DAYS_PATH = '/api_trading_days/'
FUND_DAILY_PATH = '/api_stock_fund_daily_real_dc/'
DAILY_ALL_PATH = '/api_stock_kline_daily_th/'
XMIN_PATH = '/api_stock_xmin_today/'
STOCK_KLINE_PATH = '/api_stock_kline_dc/'
NEWS_PATH = '/api_ywjh_news_dc/'
BID_ASK_PATH = '/api_stock_bid_ask_tick/'
SECTOR_FUND_PATHS = {'industry': '/api_industry_fund_daily_th/',
                     'concept': '/api_concept_fund_daily_th/'}

CODE_NAME_TYPES = ('个股', '指数', 'etf', '可转债', '行业概念', '细分行业', '特殊板块', '地域板块')

_cache = {}
_CACHE_TTL = {
    'trading_days': 12 * 3600,
    'code_names': 6 * 3600,
}


def _cached(key):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < hit[2]:
        return hit[1]
    return None


def _store(key, value, ttl):
    _cache[key] = (time.monotonic(), value, ttl)
    return value


def reset():
    _cache.clear()


def _num(value):
    if value is None or value == '':
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n else None


def code6(value):
    """'000001.SZ' → '000001'；指数 8 位代码 (1.000001) 原样保留。"""
    raw = str(value or '').strip()
    if '.' in raw:
        left, right = raw.split('.', 1)
        if len(left) == 1 and right.isdigit():
            return raw
        if len(left) == 6 and left.isdigit():
            return left
    return raw


def _date_only(value):
    raw = str(value or '').strip()
    return raw[:10] if len(raw) >= 10 else raw


# ---------- 全市场日K（含涨跌停价、复权因子、停牌/ST） ----------

def normalize_market_daily(rows):
    out = []
    for r in rows or []:
        code = code6(r.get('code'))
        if not code:
            continue
        close = _num(r.get('close'))
        prev_close = _num(r.get('prev_close'))
        item = {
            'code': code, 'date': _date_only(r.get('date')),
            'open': _num(r.get('open')), 'high': _num(r.get('high')), 'low': _num(r.get('low')),
            'close': close, 'avg_price': _num(r.get('avg_price')),
            'volume': _num(r.get('volume')), 'amount': _num(r.get('amount')),
            'turnover_rate': _num(r.get('turnover_rate')),
            'high_limit': _num(r.get('high_limit')), 'low_limit': _num(r.get('low_limit')),
            'prev_close': prev_close,
            'is_paused': bool(_num(r.get('is_paused'))), 'is_st': bool(_num(r.get('is_st'))),
            'factor': _num(r.get('factor')),
        }
        if close is not None and prev_close and prev_close > 0:
            item['pct'] = round((close / prev_close - 1) * 100, 3)
        out.append(item)
    return out


def market_daily_summary(rows):
    up = sum(1 for r in rows if (r.get('pct') or 0) > 0)
    down = sum(1 for r in rows if (r.get('pct') or 0) < 0)
    limit_up = sum(1 for r in rows if r.get('high_limit') and r.get('close') is not None
                   and r['close'] >= r['high_limit'] - 1e-6)
    limit_down = sum(1 for r in rows if r.get('low_limit') and r.get('close') is not None
                     and r['close'] <= r['low_limit'] + 1e-6)
    amounts = [r['amount'] for r in rows if r.get('amount') is not None]
    return {
        'count': len(rows), 'up': up, 'down': down,
        'flat': len(rows) - up - down,
        'limit_up': limit_up, 'limit_down': limit_down,
        'paused': sum(1 for r in rows if r.get('is_paused')),
        'st': sum(1 for r in rows if r.get('is_st')),
        'amount_total': round(sum(amounts), 2) if amounts else None,
        'with_limit_prices': sum(1 for r in rows if r.get('high_limit') and r.get('low_limit')),
    }


def market_daily_rankings(rows, limit=15):
    """全市场日K榜单：涨幅/跌幅/成交额前 N、涨停/跌停名单、停牌名单。"""
    def brief(r):
        return {'code': r.get('code'), 'close': r.get('close'), 'pct': r.get('pct'),
                'amount': r.get('amount'), 'turnover_rate': r.get('turnover_rate'),
                'high_limit': r.get('high_limit'), 'low_limit': r.get('low_limit'),
                'is_st': r.get('is_st'), 'is_paused': r.get('is_paused')}
    priced = [r for r in rows if r.get('pct') is not None]
    by_pct = sorted(priced, key=lambda r: -r['pct'])
    by_amount = sorted((r for r in rows if r.get('amount') is not None), key=lambda r: -r['amount'])
    limit_up = [r for r in rows if r.get('high_limit') and r.get('close') is not None
                and r['close'] >= r['high_limit'] - 1e-6]
    limit_down = [r for r in rows if r.get('low_limit') and r.get('close') is not None
                  and r['close'] <= r['low_limit'] + 1e-6]
    return {
        'top_gainers': [brief(r) for r in by_pct[:limit]],
        'top_losers': [brief(r) for r in by_pct[-limit:][::-1]],
        'top_amount': [brief(r) for r in by_amount[:limit]],
        'limit_up': [brief(r) for r in sorted(limit_up, key=lambda r: -(r.get('amount') or 0))],
        'limit_down': [brief(r) for r in sorted(limit_down, key=lambda r: -(r.get('amount') or 0))],
        'paused': [r['code'] for r in rows if r.get('is_paused')],
        'st_count': sum(1 for r in rows if r.get('is_st')),
    }


def attach_rankings(body):
    """把榜单挂到 market_daily 返回体；有行才计算（空日返回 None）。"""
    rows = body.get('rows') or []
    return {**body, 'rankings': market_daily_rankings(rows) if rows else None}


async def market_daily(day=None, refresh=False):
    """全市场日K（含涨跌停价）。默认读本地归档；refresh=1 打上游并归档。"""
    day = day or datetime.now(SH).date().isoformat()
    archived = await _read_archive(day)
    if archived and not refresh:
        rows = archived.get('rows') or []
        return attach_rankings({
            'ok': True, 'source': 'youzi', 'status': 'ready', 'day': day,
            'source_date': archived.get('source_date') or day, 'fetched_at': archived.get('fetched_at'),
            'rows': rows, 'summary': archived.get('summary') or market_daily_summary(rows),
            'cached': True})
    result = await youzi.call(DAILY_ALL_PATH, {'date': day}, timeout=60, ttl=0)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'day': day,
                'code': result['code'], 'reason': result['msg'], 'rows': [], 'summary': None}
    rows = normalize_market_daily(result['data'])
    if not rows:
        return {'ok': True, 'source': 'youzi', 'status': 'empty', 'day': day,
                'rows': [], 'summary': None,
                'reason': f'柚子全市场日K 尚未发布 {day}（实测当日约盘后更新；无数据时不回填昨日）'}
    dates = sorted({r['date'] for r in rows if r.get('date')})
    if dates != [day]:
        return {'ok': True, 'source': 'youzi', 'status': 'empty', 'day': day,
                'rows': [], 'summary': None,
                'reason': f'上游返回日期 {",".join(dates[:3])} 与所选日 {day} 不符，不写当日证据'}
    # 取原样上游提供的最新收件时间：用服务端接收时刻记录（源日期已在每行核对）
    data = {'rows': rows, 'summary': market_daily_summary(rows), 'source_date': day}
    await _write_archive(day, data)
    return attach_rankings({'ok': True, 'source': 'youzi', 'status': 'ready', 'day': day, 'source_date': day,
                            'rows': rows, 'summary': data['summary'], 'cached': False})


async def limit_prices(day=None):
    """从柚子全市场日K中提取 涨跌停价 / 昨收 / 停牌 / ST 标记（按代码索引）。"""
    body = await market_daily(day, refresh=False)
    rows = body.get('rows') or []
    out = {}
    for r in rows:
        out[r['code']] = {'high_limit': r.get('high_limit'), 'low_limit': r.get('low_limit'),
                          'prev_close': r.get('prev_close'), 'is_paused': r.get('is_paused'),
                          'is_st': r.get('is_st')}
    return {'ok': bool(rows), 'source': 'youzi', 'status': body.get('status'), 'day': body.get('day'),
            'reason': body.get('reason') if not rows else None,
            'count': len(out), 'prices': out}


# ---------- 归档（wb_evidence，按日一条） ----------

async def _write_archive(day, data):
    try:
        from app.services import workbench as wb
        await wb.save_evidence('youzi_daily_kline', day, {
            'ok': True, 'data': data, 'msg': ''})
    except Exception:  # noqa: BLE001 - 归档失败不影响实时返回，下一次 refresh 重试
        pass


async def _read_archive(day, api='youzi_daily_kline'):
    """读本地归档（同日期一行）：DB 不可用或没有记录时返回 None，走上游。"""
    from app.database import engine
    from sqlalchemy import text
    try:
        async with engine.connect() as c:
            row = (await c.execute(text("""SELECT status, payload, fetched_at FROM wb_evidence
                WHERE trade_date=:d AND api=:api"""), {'d': day, 'api': api})).mappings().first()
    except Exception:  # noqa: BLE001 - 归档不可读时不影响上游查询
        if api == FUND_DAILY_ARCHIVE_API or api in SECTOR_FUND_ARCHIVE_API.values():
            # 无法核对旧版时不能把它当成空分区再用一次残缺响应覆盖。
            return {'unavailable': True, 'rows': []}
        return None
    if not row or row['status'] not in ('ready', 'local') or not isinstance(row['payload'], dict):
        return None
    payload = row['payload']
    if api == FUND_DAILY_ARCHIVE_API or api in SECTOR_FUND_ARCHIVE_API.values():
        if payload.get('source_date') not in (None, day):
            return {'unavailable': True, 'rows': []}
        # 旧归档可能混日，重新核对后重算摘要，不在读取时改写原始收件。
        rows, rejected = _fund_rows(payload.get('rows') or [], day, api == FUND_DAILY_ARCHIVE_API)
        # Preserve original exclusions even though only qualified rows were archived.
        excluded = payload.get('rejected') or {}
        if isinstance(excluded,dict):
            rejected = dict(Counter(rejected) + Counter({k:v for k,v in excluded.items() if isinstance(v,int)}))
        return {'rows': rows, 'summary': None, 'source_date': day, 'day': day,
                'rejected': rejected, 'fetched_at': row['fetched_at'].isoformat() if row['fetched_at'] else None}
    return {'rows': payload.get('rows') or [], 'summary': payload.get('summary'),
            'source_date': payload.get('source_date'), 'day': day,
            'fetched_at': row['fetched_at'].isoformat() if row['fetched_at'] else None}


# ---------- 分钟行情（个股 + 指数） ----------

def normalize_minute(rows):
    grouped = {}
    for r in rows or []:
        code = code6(r.get('code'))
        t = str(r.get('time') or r.get('date') or '').strip()
        if not code or not t:
            continue
        grouped.setdefault(code, []).append({
            'code': code, 't': t, 'open': _num(r.get('open')), 'high': _num(r.get('high')),
            'low': _num(r.get('low')), 'close': _num(r.get('close')),
            'volume': _num(r.get('volume')), 'amount': _num(r.get('turnover')),
            'avg_price': _num(r.get('avg_price')),
        })
    for rows_ in grouped.values():
        rows_.sort(key=lambda x: x['t'])
    return grouped


async def minute(codes, period='1', date=None):
    codes = [str(c or '').strip() for c in codes if str(c or '').strip()][:20]
    if not codes:
        return {'ok': False, 'source': 'youzi', 'status': 'missing', 'reason': '缺少代码', 'series': {}}
    params = {'codes': '|'.join(codes), 'period': str(period)}
    if date:
        params['date'] = date
    result = await youzi.call(XMIN_PATH, params, method='POST', timeout=60, ttl=5)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'series': {}}
    series = normalize_minute(result['data'])
    return {'ok': True, 'source': 'youzi', 'status': 'ready', 'period': str(period),
            'codes': sorted(series), 'series': series, 'count': sum(len(v) for v in series.values()),
            'note': '柚子分钟行情：1分钟仅最新交易日，其他周期近 30 个交易日；指数用 8 位代码(1.000001)。'}


# ---------- 个股/指数/ETF 日线与分钟（api_stock_kline_dc） ----------

def normalize_stock_kline(rows):
    grouped = {}
    for r in rows or []:
        code = code6(r.get('代码') or r.get('code'))
        t = str(r.get('日期') or r.get('日期') or r.get('time') or '').strip()
        close = _num(r.get('收盘') if '收盘' in r else r.get('close'))
        if not code or not t or close is None:
            continue
        grouped.setdefault(code, []).append({
            't': t, 'code': code,
            'open': _num(r.get('开盘') if '开盘' in r else r.get('open')),
            'high': _num(r.get('最高') if '最高' in r else r.get('high')),
            'low': _num(r.get('最低') if '最低' in r else r.get('low')),
            'close': close,
            'volume': _num(r.get('成交量（手）') if '成交量（手）' in r else r.get('volume')),
            'amount': _num(r.get('成交额') if '成交额' in r else r.get('amount')),
            'amplitude': _num(r.get('振幅')), 'pct': _num(r.get('涨跌幅')),
            'turnover_rate': _num(r.get('换手率')),
        })
    for rows_ in grouped.values():
        rows_.sort(key=lambda x: x['t'])
    return grouped


async def stock_kline(codes, period='1d', start_date=None, end_date=None, adjust='0', ty='个股'):
    codes = [str(c or '').strip() for c in codes if str(c or '').strip()][:10]
    if not codes:
        return {'ok': False, 'source': 'youzi', 'status': 'missing', 'reason': '缺少代码', 'series': {}}
    params = {'codes': '|'.join(codes), 'period': str(period), 'adjust': str(adjust), 'ty': str(ty)}
    if start_date:
        params['start_date'] = start_date
    if end_date:
        params['end_date'] = end_date
    result = await youzi.call(STOCK_KLINE_PATH, params, method='POST', timeout=45, ttl=5)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'series': {}}
    series = normalize_stock_kline(result['data'])
    return {'ok': True, 'source': 'youzi', 'status': 'ready', 'period': str(period), 'ty': str(ty),
            'codes': sorted(series), 'series': series,
            'count': sum(len(v) for v in series.values()),
            'note': '柚子个股/ETF/LOF/指数K线：日线可查上市以来，1分钟仅最新交易日，其他分钟近30个交易日。'}


# ---------- 盘口 54 字段 ----------

BID_ASK_LEVELS = 5


def normalize_bid_ask(rows):
    out = []
    for r in rows or []:
        code = code6(r.get('代码') or r.get('code'))
        if not code:
            continue
        bids = [{'price': _num(r.get(f'买{i}价')), 'volume': _num(r.get(f'买{i}量'))}
                for i in range(1, BID_ASK_LEVELS + 1)]
        asks = [{'price': _num(r.get(f'卖{i}价')), 'volume': _num(r.get(f'卖{i}量'))}
                for i in range(1, BID_ASK_LEVELS + 1)]
        item = {
            'code': code,
            'price': _num(r.get('最新')), 'avg_price': _num(r.get('均价')),
            'pct': _num(r.get('涨幅')), 'chg': _num(r.get('涨跌')),
            'volume': _num(r.get('总手')), 'amount': _num(r.get('金额')),
            'turnover_rate': _num(r.get('换手')), 'volume_ratio': _num(r.get('量比')),
            'high': _num(r.get('最高')), 'low': _num(r.get('最低')),
            'open': _num(r.get('今开')), 'prev_close': _num(r.get('昨收')),
            'high_limit': _num(r.get('涨停')), 'low_limit': _num(r.get('跌停')),
            'outer': _num(r.get('外盘')), 'inner': _num(r.get('内盘')),
            'bid_ratio': _num(r.get('委比')), 'bid_diff': _num(r.get('委差')),
            'bids': bids, 'asks': asks,
            'flows': {
                'main': {'in': _num(r.get('主力流入')), 'out': _num(r.get('主力流出')), 'net': _num(r.get('主力净额'))},
                'super': {'in': _num(r.get('超大单流入')), 'out': _num(r.get('超大单流出')), 'net': _num(r.get('超大单净额'))},
                'large': {'in': _num(r.get('大单流入')), 'out': _num(r.get('大单流出')), 'net': _num(r.get('大单净额'))},
                'mid': {'in': _num(r.get('中单流入')), 'out': _num(r.get('中单流出')), 'net': _num(r.get('中单净额'))},
                'small': {'in': _num(r.get('小单流入')), 'out': _num(r.get('小单流出')), 'net': _num(r.get('小单净额'))},
            },
        }
        out.append(item)
    return out


async def bid_ask(codes):
    codes = [str(c or '').strip() for c in codes if str(c or '').strip()][:20]
    if not codes:
        return {'ok': False, 'source': 'youzi', 'status': 'missing', 'reason': '缺少股票代码', 'rows': []}
    result = await call_retry(BID_ASK_PATH, {'codes': '|'.join(codes)}, method='POST', timeout=30, ttl=2)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'rows': []}
    rows = normalize_bid_ask(result['data'])
    return {'ok': True, 'source': 'youzi', 'status': 'ready', 'rows': rows, 'count': len(rows),
            'note': '柚子实时盘口 54 字段（买卖五档 + 五档资金净额 + 涨跌停价），延迟约 2-5 秒。'}


# ---------- 全市场日级资金 ----------

def _fund_date(value):
    raw = str(value or '').strip()
    if len(raw) in (8, 10):
        try:
            return date.fromisoformat(raw).isoformat()
        except ValueError:
            return None
    stamp = quote_time(raw)
    return stamp.date().isoformat() if stamp else None


def _fund_rows(rows, day, stock):
    """核对业务日和上海源时钟，按代码取同日最后一个无歧义版本。"""
    field = 'uptime' if stock else 'update_time'
    timed = any(isinstance(r, dict) and r.get(field) not in (None, '') for r in rows)
    now = datetime.now(SH)
    today = now.date().isoformat()
    rejected = Counter()
    by_code = {}
    for r in rows:
        code = str(r.get('code') or '').strip() if isinstance(r, dict) else ''
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            rejected['invalid_code'] += 1
            continue
        if not day or day > today or _fund_date(r.get('date')) != day:
            rejected['wrong_day'] += 1
            continue
        # 兼容仅标业务日的老包，不代填源时间。有时钟的包不能混入无时钟行。
        stamp = quote_time(r.get(field))
        if timed and (not stamp or stamp.date().isoformat() != day or stamp > now):
            rejected['source_clock'] += 1
            continue
        if any(isinstance(v, float) and not math.isfinite(v) for v in r.values()):
            rejected['invalid_number'] += 1
            continue
        item = {**r, 'date': day, 'code': code}
        if code in by_code:
            old_at, old = by_code[code]
            if stamp == old_at and item != old:
                # 同一代码、同一源时刻却有两组值，不能按响应顺序任选一组。
                rejected['conflict'] += 1 + int(old is not None)
                by_code[code] = (stamp, None)
                continue
            if stamp == old_at or stamp < old_at:
                rejected['duplicate'] += 1
                continue
            rejected['duplicate'] += int(old is not None)
        by_code[code] = (stamp, item)
    return [item for _, item in by_code.values() if item is not None], dict(rejected)


_fund_lock = asyncio.Lock()  # 单 leader，仅保护本地比较和发布，上游请求不持锁。


def _regression(old, new, clock, value):
    if not new or (old.get(value) is not None and new.get(value) is None):
        return True
    prior = quote_time(old.get(clock))
    if not prior:
        return False
    stamp = quote_time(new.get(clock))
    return (not stamp or stamp < prior or
            (stamp == prior and old.get(value) is not None and old[value] != new.get(value)))


async def _publish_fund(day, normalized, raw_count, kind=None):
    """逐行核验后才发布。缺失旧代码、时钟倒退或同刻冲突时保留原归档。"""
    stock = kind is None
    api = FUND_DAILY_ARCHIVE_API if stock else SECTOR_FUND_ARCHIVE_API[kind]
    clock, value = ('uptime', 'main') if stock else ('update_time', 'net')
    summary = fund_daily_summary if stock else sector_fund_summary
    rows, rejected = _fund_rows(normalized, day, stock)
    if raw_count > len(normalized):
        rejected['invalid_code'] = rejected.get('invalid_code', 0) + raw_count - len(normalized)
    body = dict(ok=True, source='youzi', day=day, rows=[], count=0, summary=None, rejected=rejected)
    if not stock:
        body['kind'] = kind
    if not rows or not any(r.get(value) is not None for r in rows):
        return dict(body, status='empty', upstream_dates=sorted({r['date'] for r in normalized if r['date']}),
                    reason=f'资金源日期或时钟与 {day} 不符，或无有效资金行，不写当日证据')
    partial = any(k != 'duplicate' for k in rejected)
    body.update(status='partial' if partial else 'ready', rows=rows, count=len(rows),
                source_date=day, cached=False, summary=summary(rows))
    if partial:
        body['reason'] = f'资金已核验 {len(rows)} 行，隔离异常行 {rejected}'
    async with _fund_lock:
        archive = await _read_archive(day, api) or {}
        if archive.get('unavailable'):
            return dict(body, status='partial', reason='旧归档暂不可核验，未覆盖')
        old = archive.get('rows') or []
        incoming = {r['code']: r for r in rows}
        if any(_regression(r, incoming.get(r['code']), clock, value) for r in old):
            return dict(body, rows=old, count=len(old), summary=summary(old), cached=True,
                        status='partial', fetched_at=archive.get('fetched_at'),
                        reason='资金覆盖或时钟倒退、同刻冲突，保留上次归档')
        if old and len(old) == len(rows) and all(incoming[r['code']] == r for r in old):
            return dict(body, cached=True, fetched_at=archive.get('fetched_at'))
        data = dict(rows=rows, summary=body['summary'], source_date=day, rejected=rejected)
        saved = (await _write_fund_archive(day, data) if stock else
                 await _write_sector_fund_archive(kind, day, data))
        if saved is False:
            return dict(body, status='partial', reason='资金归档失败，等待下轮采集')
    return body


def normalize_fund_daily(rows):
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        code = code6(r.get('code'))
        if not code:
            continue
        out.append({
            'code': code, 'name': str(r.get('name') or '').strip(),
            'date': _fund_date(r.get('date')), 'uptime': r.get('uptime'),
            'price': _num(r.get('最新价')), 'pct': _num(r.get('涨跌幅')),
            'main': _num(r.get('主力净额')), 'main_pct': _num(r.get('主力净占比')),
            'super': _num(r.get('超大单净额')), 'super_pct': _num(r.get('超大单净占比')),
            'large': _num(r.get('大单净额')), 'large_pct': _num(r.get('大单净占比')),
            'mid': _num(r.get('中单净额')), 'mid_pct': _num(r.get('中单净占比')),
            'small': _num(r.get('小单净额')), 'small_pct': _num(r.get('小单净占比')),
        })
    return out


def fund_daily_summary(rows):
    main = [r['main'] for r in rows if r.get('main') is not None]
    dates = sorted({r['date'] for r in rows if r.get('date')})
    ordered = sorted((r for r in rows if r.get('main') is not None), key=lambda x: -x['main'])
    return {'count': len(rows), 'date': dates[-1] if dates else None,
            'main_net_total': round(sum(main), 2) if main else None,
            'top_inflow': ordered[:10], 'top_outflow': ordered[-10:][::-1]}


FUND_DAILY_ARCHIVE_API = 'youzi_fund_daily'


async def _write_fund_archive(day, data):
    try:
        from app.services import workbench as wb
        await wb.save_evidence(FUND_DAILY_ARCHIVE_API, day, {'ok': True, 'data': data, 'msg': ''})
    except Exception:  # noqa: BLE001 - 归档失败不影响实时返回，下一次定时任务重试
        return False


async def fund_daily(day=None, refresh=False):
    """全市场日级资金。源接口只有当日实时快照：当日打上游并归档，历史日期只读本地归档。"""
    today = datetime.now(SH).date().isoformat()
    day = day or today
    if day != today:
        archived = await _read_archive(day, FUND_DAILY_ARCHIVE_API)
        rows = (archived or {}).get('rows') or []
        if rows:
            return {'ok': True, 'source': 'youzi', 'status': 'ready', 'day': day,
                    'source_date': archived.get('source_date') or day, 'cached': True,
                    'fetched_at': archived.get('fetched_at'),
                    'rows': rows, 'count': len(rows),
                    'summary': archived.get('summary') or fund_daily_summary(rows),
                    'note': '柚子全市场日级资金（个股主力/超大/大/中/小单净额与占比），来自当日归档。'}
        return {'ok': True, 'source': 'youzi', 'status': 'empty', 'day': day, 'cached': False,
                'rows': [], 'count': 0, 'summary': None,
                'reason': f'没有 {day} 的柚子全市场资金归档（源接口只有当日快照，需收盘后定时归档）'}
    result = await youzi.call(FUND_DAILY_PATH, {}, timeout=45, ttl=30)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'rows': []}
    rows = normalize_fund_daily(result['data'])
    if not rows:
        return {'ok': True, 'source': 'youzi', 'status': 'empty', 'day': day,
                'rows': [], 'count': 0, 'summary': None,
                'reason': f'柚子全市场资金尚未发布 {day}'}
    body = await _publish_fund(day, rows, len(result['data']))
    return {**body, 'note': '柚子全市场日级资金（个股主力/超大/大/中/小单净额与占比）。'}


# ---------- 要闻资讯 ----------

def normalize_news(rows):
    out = []
    for r in rows or []:
        out.append({
            'id': str(r.get('id') or ''), 'date': _date_only(r.get('date')),
            'show_time': str(r.get('showTime') or ''), 'media': str(r.get('mediaName') or '').strip(),
            'title': str(r.get('title') or '').strip(), 'summary': str(r.get('summary') or '').strip(),
            'url': str(r.get('uniqueUrl') or '').strip(),
        })
    out.sort(key=lambda x: x['show_time'], reverse=True)
    return out


async def news(day=None, limit=100):
    params = {'date': day} if day else {}
    result = await youzi.call(NEWS_PATH, params, timeout=30, ttl=300)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'rows': []}
    rows = normalize_news(result['data'])
    total = len(rows)
    if limit and limit > 0:
        rows = rows[:limit]
    dates = sorted({r['date'] for r in rows if r.get('date')})
    return {'ok': True, 'source': 'youzi', 'status': 'ready' if rows else 'empty',
            'day': day or (dates[-1] if dates else None), 'dates': dates,
            'rows': rows, 'count': len(rows), 'total': total,
            'note': '柚子要闻资讯（api_ywjh_news_dc，每 10 分钟更新，可回查近一年）。'}


# ---------- 基础信息目录 ----------

def normalize_code_names(rows):
    out = []
    for r in rows or []:
        code = str(r.get('code') or '').strip()
        if not code:
            continue
        out.append({'code': code, 'name': str(r.get('name') or '').strip(),
                    'start_date': _date_only(r.get('start_date')), 'end_date': _date_only(r.get('end_date')),
                    'type': str(r.get('type') or '').strip(), 'update_time': str(r.get('update_time') or '')})
    return out


async def code_names(ty='个股', refresh=False):
    ty = str(ty or '个股')
    if ty not in CODE_NAME_TYPES:
        return {'ok': False, 'source': 'youzi', 'status': 'missing',
                'reason': f'ty 只能是 {"/".join(CODE_NAME_TYPES)}', 'rows': []}
    key = ('code_names', ty)
    if not refresh:
        hit = _cached(key)
        if hit is not None:
            return {**hit, 'cached': True}
    result = await youzi.call(CODE_NAME_PATH, {'ty': ty}, timeout=45, ttl=3600)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'rows': []}
    rows = normalize_code_names(result['data'])
    body = {'ok': True, 'source': 'youzi', 'status': 'ready', 'ty': ty, 'rows': rows,
            'count': len(rows), 'cached': False}
    _store(key, body, _CACHE_TTL['code_names'])
    return body


# ---------- 交易日表 ----------

async def trading_days(refresh=False):
    key = ('trading_days',)
    if not refresh:
        hit = _cached(key)
        if hit is not None:
            return {**hit, 'cached': True}
    result = await youzi.call(TRADING_DAYS_PATH, {}, timeout=30, ttl=3600)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'days': []}
    days = sorted({_date_only(r.get('trade_date')) for r in (result['data'] or []) if r.get('trade_date')})
    today = datetime.now(SH).date().isoformat()
    body = {'ok': True, 'source': 'youzi', 'status': 'ready' if days else 'empty',
            'days': days, 'count': len(days),
            'first': days[0] if days else None, 'last': days[-1] if days else None,
            'last_elapsed': max((d for d in days if d <= today), default=None),
            'note': '柚子交易日表（含未来排期，last_elapsed 为截至今日最后一个交易日）。'}
    _store(key, body, _CACHE_TTL['trading_days'])
    return body


# ---------- 行业 / 概念资金（同花顺板块资金，日级） ----------

def normalize_sector_fund(rows):
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        code = str(r.get('code') or '').strip()
        if not code:
            continue
        short = code.split('.')[0]
        out.append({
            'code': short, 'source_code': code, 'date': _fund_date(r.get('date')),
            'name': str(r.get('名称') or '').strip(),
            'price': _num(r.get('现价')), 'pct': _num(r.get('涨跌幅')),
            'inflow': _num(r.get('流入资金')), 'outflow': _num(r.get('流出资金')),
            'net': _num(r.get('净额')), 'companies': _num(r.get('公司家数')),
            'leader': str(r.get('领涨股') or '').strip(),
            'leader_pct': _num(r.get('领涨股涨幅')), 'leader_price': _num(r.get('领涨股当前价')),
            'update_time': str(r.get('update_time') or ''),
        })
    return out


def sector_fund_summary(rows, limit=10):
    nets = [r['net'] for r in rows if r.get('net') is not None]
    ordered = sorted((r for r in rows if r.get('net') is not None), key=lambda r: -r['net'])
    return {
        'count': len(rows),
        'date': max((r['date'] for r in rows if r.get('date')), default=None),
        'net_total': round(sum(nets), 2) if nets else None,
        'inflow_count': sum(1 for r in rows if (r.get('net') or 0) > 0),
        'outflow_count': sum(1 for r in rows if (r.get('net') or 0) < 0),
        'top_inflow': ordered[:limit],
        'top_outflow': ordered[-limit:][::-1],
    }


SECTOR_FUND_ARCHIVE_API = {'industry': 'youzi_sector_fund_industry',
                           'concept': 'youzi_sector_fund_concept'}


async def _write_sector_fund_archive(kind, day, data):
    try:
        from app.services import workbench as wb
        await wb.save_evidence(SECTOR_FUND_ARCHIVE_API[kind], day, {'ok': True, 'data': data, 'msg': ''})
    except Exception:  # noqa: BLE001 - 归档失败不影响实时返回，下一次定时任务重试
        return False


async def sector_fund(kind='industry', date=None, refresh=False):
    """同花顺行业/概念资金（含领涨股）。值为源口径（亿元）。

    源接口只保留「最新一个已发布交易日」的行（盘中=上一交易日，收盘后约 15:10 换成当日），
    不按日期返回历史，所以要按日归档：
    - 指定日期：先读 wb_evidence 归档；没有就查上游，只有当上游行内日期 == 请求日才归档并返回；
    - 不指定日期：返回上游最新一个已发布交易日（旧行为），顺手把它归档。
    """
    kind = str(kind or 'industry')
    path = SECTOR_FUND_PATHS.get(kind)
    if not path:
        return {'ok': False, 'source': 'youzi', 'status': 'missing',
                'reason': 'kind 只能是 industry/concept', 'rows': []}
    if date and not refresh:
        archived = await _read_archive(date, SECTOR_FUND_ARCHIVE_API[kind]) or {}
        rows = archived.get('rows') or []
        if rows:
            return {'ok': True, 'source': 'youzi', 'status': 'ready', 'kind': kind, 'day': date,
                    'source_date': archived.get('source_date') or date, 'cached': True,
                    'fetched_at': archived.get('fetched_at'), 'rows': rows, 'count': len(rows),
                    'summary': archived.get('summary') or sector_fund_summary(rows),
                    'note': '同花顺行业/概念资金（净额/流入/流出单位为亿元，源字段原值）· 读本地归档'}
    result = await youzi.call(path, {'current': '0'}, timeout=45, ttl=120)
    if not result['ok']:
        return {'ok': False, 'source': 'youzi', 'status': 'error', 'code': result['code'],
                'reason': result['msg'], 'rows': []}
    rows = normalize_sector_fund(result['data'])
    if not rows:
        return {'ok': True, 'source': 'youzi', 'status': 'empty', 'kind': kind, 'day': date,
                'rows': [], 'summary': None,
                'reason': f'柚子{kind}资金尚未发布（上游返回空）'}
    target = date or max((r['date'] for r in rows if r['date']), default=None)
    body = await _publish_fund(target, rows, len(result['data']), kind)
    return {**body, 'note': '同花顺行业/概念资金（净额/流入/流出单位为亿元，源字段原值）· 领涨股来自源'}
