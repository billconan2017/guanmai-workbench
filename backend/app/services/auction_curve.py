"""集合竞价分时（09:15–09:25）：来自量脉逐笔 market_tick_today / market_tick_history。

量脉目录没有专门的「09:15–09:25 每 3 秒竞价快照」接口（已向平台确认），但逐笔
接口的返回覆盖了竞价时段：600171 在 2026-12-15 的 09:15:02–09:24:59 每 3 秒一条
（p 为虚拟撮合价；v 在竞价段实测单调递增 31600→400600，与文档写的「单笔量」
不一致，口径未确认），09:25:02 为开盘撮合结果。

本模块只做「读出竞价钱」：按分钟取最后一笔作为该分钟竞价点，附带该笔的原始 v
（不做任何单位换算，也不拿 v 画量柱）。不补、不插值；没有数据就返回 missing。
盘中（09:30 之后）是否展示由前端决定（当天进入连续竞价后隐藏）。
"""
import re
import time
from datetime import datetime

from app.liangmai.parsing import number
from app.services.data_evidence import SH

TTL = 20
AUCTION_END = '09:30:00'
_cache = {}


def _rows(data):
    if isinstance(data, dict):
        for key in ('data', 'list', 'rows'):
            v = data.get(key)
            if isinstance(v, list):
                return v
    return data if isinstance(data, list) else []


def points(rows):
    """竞价段逐笔 → 每分钟最后一个点的价格（元）与该笔源 v。"""
    by_minute = {}
    for r in rows or []:
        t = str(r.get('t') or '')
        if len(t) < 5:
            continue
        if len(t) == 5:
            t = t + ':00'
        if t >= AUCTION_END:
            continue
        p = number(r.get('p'))
        if p is None or p <= 0:
            continue
        by_minute[t[:5]] = dict(hm=t[:5], price=round(float(p), 4),
                                v=number(r.get('v')), at=t)
    return [by_minute[hm] for hm in sorted(by_minute)]


async def read(code, day):
    """code: 6 位代码；day: YYYY-MM-DD。今天走 market_tick_today，历史走 market_tick_history。"""
    if not re.fullmatch(r'\d{6}', code or ''):
        return dict(code=code, day=day, status='missing', points=[], reason='证券代码需为六位数字')
    today = datetime.now(SH).date().isoformat()
    if day > today:
        return dict(code=code, day=day, status='missing', points=[], reason='不能读取未来交易日')
    hit = _cache.get((code, day))
    now = time.monotonic()
    if hit and now - hit[0] < (TTL if day == today else 600):
        return hit[1]
    from app.liangmai.client import liangmai
    from app.liangmai.bucket import foreground_chart
    if day == today:
        api, params = 'market_tick_today', {'code': code}
    else:
        api, params = 'market_tick_history', {'ts_code': code, 'trade_date': day}
    token = foreground_chart.set(True)
    try:
        result = await liangmai.call(api, params, ttl=TTL, timeout=40)
    finally:
        foreground_chart.reset(token)
    if not result.get('ok'):
        return dict(code=code, day=day, status='missing', points=[],
                    reason=result.get('msg') or '逐笔暂不可用', source_api=api)
    rows = _rows(result.get('data'))
    pts = points(rows)
    if not pts:
        return dict(code=code, day=day, status='missing', points=[],
                    reason='未取到 09:15–09:25 的竞价逐笔', source_api=api)
    shaped = dict(code=code, day=day, status='ready', points=pts, source_api=api,
                  through=pts[-1]['at'], count=len(pts),
                  note='竞价段每分钟取该分钟最后一笔撮合价；v 为源字段原值，竞价段量口径未确认，不画量柱。')
    _cache[(code, day)] = (now, shaped)
    if len(_cache) > 128:
        _cache.pop(next(iter(_cache)))
    return shaped


def reset():
    _cache.clear()
