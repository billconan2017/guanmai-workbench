"""龙虎榜游资名称 → 操盘风格（量脉 lhb_trader_names 静态名录，交易日盘后更新）。

席位行的 `trader`（yzmc）是游资名（如「量化打板」「温州帮」），名录给出对应风格说明。
这里只做展示标注，不进入评分或成交逻辑；当天抓一次、缓存到本地 JSON，读失败就
沿用旧缓存，没有缓存时不编造。
"""
import json
import os
import time
from datetime import datetime
from pathlib import Path

from app.services.data_evidence import SH

CACHE = Path.home() / '.local/share/guanmai/cache/trader_styles.json'
TTL = 3600
_mem = {'at': 0.0, 'styles': None, 'day': None}


def _read():
    try:
        data = json.loads(CACHE.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(payload):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False))
    os.replace(tmp, CACHE)


def styles():
    """同步读取已缓存的名录（不联网）。键是游资名，值是风格说明。"""
    now = time.monotonic()
    if _mem['styles'] is not None and now - _mem['at'] < TTL:
        return _mem['styles']
    data = _read() or {}
    table = data.get('styles') if isinstance(data.get('styles'), dict) else {}
    _mem.update(styles=table, at=now, day=data.get('day'))
    return table


def meta():
    data = _read() or {}
    return dict(day=data.get('day'), count=len(data.get('styles') or {}),
                fetched_at=data.get('fetched_at'))


async def ensure(force=False, day=None):
    """当天已缓存就直接用；否则拉一次名录。任何失败都只保留旧缓存。"""
    today = day or datetime.now(SH).date().isoformat()
    cached = _read()
    if cached and cached.get('day') == today and not force:
        return cached
    from app.liangmai.client import liangmai
    try:
        result = await liangmai.call('lhb_trader_names', {}, ttl=0, timeout=30)
    except Exception:  # noqa: BLE001 — 名录失败不能影响龙虎榜读取
        return cached
    rows = result.get('data') if result.get('ok') else None
    if not isinstance(rows, list):
        return cached
    table = {}
    for row in rows:
        if isinstance(row, dict) and row.get('youziName'):
            table[str(row['youziName']).strip()] = str(row.get('cpfg') or '').strip()
    if not table:
        return cached
    payload = dict(day=today, styles=table, count=len(table), fetched_at=datetime.now(SH).isoformat())
    try:
        _write(payload)
    except OSError:
        pass
    _mem.update(styles=None, at=0.0, day=today)
    return payload


def annotate(body):
    """把坐席的 trader 映射出 style 标注；不改动已归档的原始 body。"""
    if not isinstance(body, dict):
        return body
    table = styles() or {}
    out = {**body}
    items = []
    for item in body.get('items') or []:
        row = {**item}
        for side in ('buy_seats', 'sell_seats'):
            row[side] = [{**seat, 'style': table.get(str(seat.get('trader') or '').strip())}
                         for seat in (item.get(side) or [])]
        items.append(row)
    out['items'] = items
    out['trader_styles'] = meta()
    return out


def reset():
    _mem.update(styles=None, at=0.0, day=None)
