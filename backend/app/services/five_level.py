"""量脉 market_five 五档盘口：只在实盘查看单只证券时按需取用。

五档是瞬时盘口快照，不进证据库、不参与评分；只在 /api/live/five/{code} 暴露。

刷新策略（stale-while-revalidate + 单飞）：
- TTL 内（5 秒）直接回缓存；
- 缓存过期但年龄 < STALE_MAX：立刻回旧值并标注 `stale: true`，后台只发一次刷新
  （开盘首分钟上游偶发 10 秒级慢响应，面板 5 秒轮询不能跟着卡住）；
- 同一代码同时只允许一个上游请求在飞，多个轮询共享同一次调用；
- 上游失败时，STALE_MAX 内的旧值仍可回（标注 stale），超过则如实返回 missing。
"""
import asyncio
from datetime import datetime
import logging
import time

from app.liangmai.parsing import number
from app.services.data_evidence import SH

TTL = 5
STALE_MAX = 20
_cache = {}
_inflight = {}
_log = logging.getLogger(__name__)


def normalize(data):
    """Return the five ask/bid levels with their source-unit volumes."""
    if not isinstance(data, dict):
        return None
    ps, pb = data.get('ps') or [], data.get('pb') or []
    vs, vb = data.get('vs') or [], data.get('vb') or []
    if len(ps) < 5 or len(pb) < 5:
        return None
    levels = []
    for i in range(5):
        levels.append(dict(level=i + 1,
                           ask=number(ps[i]), ask_volume=number(vs[i]) if i < len(vs) else None,
                           bid=number(pb[i]), bid_volume=number(vb[i]) if i < len(vb) else None))
    return dict(levels=levels, time=str(data.get('t') or '') or None,
                volume_unit='源单位', source_api='market_five')


def missing(code, day, reason):
    return dict(code=code, date=day, status='missing', levels=[], reason=reason)


async def _upstream(code):
    """一次真实上游调用（前台优先，避免排在历史回补后面）。"""
    from app.liangmai.bucket import foreground_chart
    from app.liangmai.client import liangmai
    token = foreground_chart.set(True)
    try:
        return await liangmai.call('market_five', {'ts_code': code}, ttl=TTL, timeout=30)
    finally:
        foreground_chart.reset(token)


async def _load(code, today):
    try:
        result = await _upstream(code)
    except Exception as exc:  # noqa: BLE001 — 上游异常不能让轮询请求 500
        _log.warning('market_five 上游异常 %s (%s)', code, type(exc).__name__)
        return missing(code, today, '五档上游请求异常')
    shaped = normalize(result.get('data')) if result.get('ok') else None
    if not shaped:
        # 一次上游抖动不覆盖仍在有效期内的缓存。
        return missing(code, today, result.get('msg') or '五档暂不可用')
    shaped.update(code=code, date=today, status='ready',
                  fetched_at=(result.get('_meta') or {}).get('fetchedAt') or datetime.now(SH).isoformat())
    _cache[code] = (time.monotonic(), shaped)
    if len(_cache) > 64:
        _cache.pop(next(iter(_cache)))
    return shaped


def _ensure_task(code, today):
    task = _inflight.get(code)
    if task is not None and not task.done():
        return task
    task = asyncio.create_task(_load(code, today))
    _inflight[code] = task
    for key in [k for k, t in _inflight.items() if t.done() and k != code][:32]:
        _inflight.pop(key, None)
    return task


def _serve(hit, now, stale):
    payload = dict(hit[1])
    payload['stale'] = stale
    payload['age_seconds'] = round(max(0.0, now - hit[0]), 1)
    return payload


async def read(code, day=None):
    """今天返回当前五档；历史日期直接说没有（五档不可回溯）。"""
    today = datetime.now(SH).date().isoformat()
    if day and day != today:
        return dict(code=code, date=day, status='missing', levels=[],
                    reason='五档盘口只有当前快照，不能回溯历史日期')
    now = time.monotonic()
    hit = _cache.get(code)
    if hit and now - hit[0] < TTL:
        return _serve(hit, now, stale=False)
    task = _ensure_task(code, today)
    if hit and now - hit[0] < STALE_MAX:
        # 先回旧值，后台刷新；面板不必等上游。
        return _serve(hit, now, stale=True)
    result = await asyncio.shield(task)
    if result.get('status') == 'ready':
        hit = _cache.get(code)
        if hit:
            return _serve(hit, time.monotonic(), stale=False)
        return result
    if hit and time.monotonic() - hit[0] < STALE_MAX:
        return _serve(hit, time.monotonic(), stale=True)
    return result


async def local(code, day=None):
    from app.services.viewed_quote import local_panel
    return await local_panel(code,day,api='market_five',cache=_cache,inflight=_inflight,
                             start=_ensure_task,ttl=TTL,max_age=STALE_MAX,missing=missing)


def reset():
    _cache.clear()
    for task in _inflight.values():
        if not task.done():
            try:
                task.cancel()
            except RuntimeError:  # 任务属于别的事件循环时忽略
                pass
    _inflight.clear()
