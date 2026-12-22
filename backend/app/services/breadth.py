"""v9 I段：涨跌家数全站唯一权威口径（纯函数）。

口径决议（以 market_mood.summarize 既有过滤链为权威，〇段基线证据支持）：
- 池范围：全市场含北交所（代码前缀 00/30/60/68/43/83/87/88/92），
  剔除 source_date(t) != day 的旧值、pct 缺失、价格<=0（停牌无成交）、
  basic_stock_list 身份表之外的代码（若身份表可用）。
- 涨跌判定：pct>0 上涨、pct<0 下跌、pct==0 平盘单列（不并入涨跌）。
- 数据时点：以快照 fetched_at 为 as_of，不混用收盘与实时。
输出 {up, down, flat, limit_up, limit_down, pool_total, as_of, exclusions, pct_up}。
今日总览/标的工作台/复盘宽度/竞价统计一律调用本服务或读其 JSON，禁止自算。
"""
from __future__ import annotations

from app.liangmai.parsing import number, records, snapshot_records, source_date

PREFIXES = ('00', '30', '60', '68', '43', '83', '87', '88', '92')


def _iso_sh(value):
    """as_of 统一为北京时间 ISO 字符串（H段契约：用户一眼看懂几点的数据）。

    datetime/ISO 串/yyyymmddHHMMSS 都经 data_evidence.quote_time 归一到 Asia/Shanghai；
    无法解析时保留原字符串（不造时间），None 保持 None。
    """
    if value is None:
        return None
    from app.services.data_evidence import quote_time
    dt = quote_time(value)
    return dt.isoformat() if dt is not None else str(value)


def compute(snapshot_payload, day, *, identities=None, limit_up=None,
            limit_down=None, as_of=None) -> dict:
    """输入统一快照 payload（market_snapshot_all 原始记录），输出权威家数。

    identities: set[str] | None，basic_stock_list 身份表；None 表示不校验。
    limit_up/limit_down: int | None，来自涨跌停池（缺失保留 None，不填零）。
    """
    quotes: dict[str, float] = {}
    excl = {'bad_code': 0, 'stale_time': 0, 'no_pct': 0, 'no_price': 0, 'not_listed': 0}
    for r in snapshot_records(snapshot_payload):
        code = str(r.get('dm') or r.get('code') or '').split('.')[0]
        if len(code) != 6 or not code.startswith(PREFIXES):
            excl['bad_code'] += 1
            continue
        if source_date(r.get('t')) != day:
            excl['stale_time'] += 1
            continue
        pct = number(r.get('pc'))
        if pct is None:
            excl['no_pct'] += 1
            continue
        if (number(r.get('p')) or 0) <= 0:
            excl['no_price'] += 1
            continue
        if identities is not None and code not in identities:
            excl['not_listed'] += 1
            continue
        quotes[code] = pct
    up = sum(p > 0 for p in quotes.values())
    down = sum(p < 0 for p in quotes.values())
    flat = len(quotes) - up - down
    return {
        'day': day,
        'up': up if quotes else None, 'down': down if quotes else None,
        'flat': flat if quotes else None,
        'limit_up': limit_up, 'limit_down': limit_down,
        'pool_total': len(quotes), 'as_of': _iso_sh(as_of),
        'pct_up': round(100 * up / len(quotes), 1) if quotes else None,
        'exclusions': excl,
        'caliber': '全市场含北交所；剔除停牌(价格<=0)/旧时间/无涨幅；平盘单列；口径=breadth.py v9-I',
    }


def from_rows(rows, day=None, *, as_of=None) -> dict:
    """竞价/复盘等已归一行情（code/pct/price/t）→ 映射到快照键后走同一 compute。

    竞价行无 t 字段：day 给定时以 day 作为快照日期标签（09:25 竞价属当日，
    非旧值冒充）；as_of 传 uptime。过滤链与全站唯一口径完全一致。
    """
    payload = [{'dm': r.get('code') or r.get('dm'), 'pc': r.get('pct'),
                'p': r.get('price'), 't': r.get('t') or day}
               for r in rows or [] if isinstance(r, dict)]
    return compute(payload, day, as_of=as_of)


def from_evidence(ev: dict, day: str) -> dict:
    """从 wb_evidence 字典计算（与 market_mood.summarize 同源过滤链）。"""
    from app.services.market_mood import pool
    snap = ev.get('market_snapshot_all', {})
    payload = snap.get('payload') if snap.get('status') in ('ready', 'local') else None
    identities = pool(ev, 'basic_stock_list')
    up_pool = pool(ev, 'stockpool_limit_up')
    down_pool = pool(ev, 'stockpool_limit_down')
    fetched = snap.get('fetched_at')
    return compute(
        payload, day,
        identities=set(identities) if identities is not None else None,
        limit_up=len(up_pool) if up_pool is not None else None,
        limit_down=len(down_pool) if down_pool is not None else None,
        as_of=fetched,
    )