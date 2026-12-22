"""量脉 market_indicator 单股技术指标快照：量比 / 涨速 / N 日涨幅换手。

只做瞬时只读展示，不进证据库、不参与评分；只在 /api/live/indicator/{code} 暴露。
它补的正是 market_snapshot_all 切到 quote 形状时缺失的 lb（量比）与涨速维度。

刷新策略同 five_level.py（stale-while-revalidate + 单飞）：
- TTL 内直接回缓存；
- 过期但年龄 < STALE_MAX：立刻回旧值并标注 stale，后台只发一次刷新；
- 同一代码同时只允许一个上游请求在飞；
- 上游失败时 STALE_MAX 内的旧值仍可回（stale），超过则如实 missing。
"""
import asyncio
from datetime import datetime
import logging
import time

from app.liangmai.parsing import number
from app.services.data_evidence import SH

TTL = 15
STALE_MAX = 60
_cache = {}
_inflight = {}
_log = logging.getLogger(__name__)


def normalize(data):
    """量脉 market_indicator 单条对象 → 命名字段（量比/涨速/N日涨幅换手）。"""
    if not isinstance(data, dict):
        return None
    if data.get('lb') is None and data.get('om') is None and data.get('fm') is None:
        return None
    return dict(time=str(data.get('time') or '') or None,
                volume_ratio=number(data.get('lb')),
                change_1m=number(data.get('om')),
                change_5m=number(data.get('fm')),
                change_3d=number(data.get('3d')),
                change_5d=number(data.get('5d')),
                change_10d=number(data.get('10d')),
                turnover_3d=number(data.get('3t')),
                turnover_5d=number(data.get('5t')),
                turnover_10d=number(data.get('10t')),
                source_api='market_indicator')


def missing(code, day, reason):
    return dict(code=code, date=day, status='missing', reason=reason)


async def _upstream(code):
    """一次真实上游调用（前台优先，避免排在历史回补后面）。"""
    from app.liangmai.bucket import foreground_chart
    from app.liangmai.client import liangmai
    token = foreground_chart.set(True)
    try:
        return await liangmai.call('market_indicator', {'full_code': code}, ttl=TTL, timeout=30)
    finally:
        foreground_chart.reset(token)


async def _load(code, today):
    try:
        result = await _upstream(code)
    except Exception as exc:  # noqa: BLE001 — 上游异常不能让轮询请求 500
        _log.warning('market_indicator 上游异常 %s (%s)', code, type(exc).__name__)
        return missing(code, today, '技术指标上游请求异常')
    shaped = normalize(result.get('data')) if result.get('ok') else None
    if not shaped:
        return missing(code, today, result.get('msg') or '技术指标暂不可用')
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
    """今天返回当前技术指标；历史日期直接说没有（量比/涨速不可回溯）。"""
    today = datetime.now(SH).date().isoformat()
    if day and day != today:
        return dict(code=code, date=day, status='missing',
                    reason='技术指标只有当前快照，不能回溯历史日期')
    now = time.monotonic()
    hit = _cache.get(code)
    if hit and now - hit[0] < TTL:
        return _serve(hit, now, stale=False)
    task = _ensure_task(code, today)
    if hit and now - hit[0] < STALE_MAX:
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
    return await local_panel(code,day,api='market_indicator',cache=_cache,inflight=_inflight,
                             start=_ensure_task,ttl=TTL,max_age=STALE_MAX,missing=missing)


def reset():
    _cache.clear()
    for task in _inflight.values():
        if not task.done():
            try:
                task.cancel()
            except RuntimeError:
                pass
    _inflight.clear()
