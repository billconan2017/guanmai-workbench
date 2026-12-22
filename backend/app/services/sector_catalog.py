"""本地板块目录：柚子（同花顺口径）行业 881xxx 与概念 885xxx 的名称→代码映射。

只在需要时刷新（默认 6 小时 TTL，落盘 `warehouse/sectors/catalog.json`），
量脉仍是主源；这里只提供**板块划分与板块K线**这类量脉缺失的维度（量脉 idx_*
只认指数代码，板块代码会 404）。刷新失败保留旧目录，不编造。
"""
import json
import os
import time
from datetime import datetime

from app.services.data_evidence import SH

CATALOG_PATH = __import__('pathlib').Path.home() / '.local/share/guanmai/warehouse/sectors/catalog.json'
TTL_SECONDS = 6 * 3600
_mem = {'at': 0.0, 'data': None}


def _read_disk():
    try:
        data = json.loads(CATALOG_PATH.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_disk(data):
    CATALOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CATALOG_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, CATALOG_PATH)


def _shape(rows, kind):
    out = []
    for r in rows or []:
        code = str(r.get('code') or '').strip()
        name = str(r.get('名称') or '').strip()
        if not code or not name:
            continue
        short = code.split('.')[0]
        if not (len(short) == 6 and short.isdigit()):
            continue
        out.append({'code': short, 'source_code': code, 'kind': kind, 'name': name,
                    'members': _num(r.get('公司家数')), 'leader': r.get('领涨股') or None})
    out.sort(key=lambda x: x['name'])
    return out


def _num(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return int(n) if n == int(n) else n


async def refresh(force=False):
    """刷新目录（行业 + 概念）。返回目录 dict；任何失败沿用旧目录。"""
    now = time.monotonic()
    cached = _mem['data'] if (_mem['data'] and now - _mem['at'] < TTL_SECONDS) else None
    if cached and not force:
        return cached
    disk = _read_disk()
    if disk and not force and disk.get('day') == datetime.now(SH).date().isoformat():
        _mem.update(data=disk, at=now)
        return disk
    from app.youzi import service as ysvc
    industries = await ysvc.call_industry_fund()
    concepts = await ysvc.call_concept_fund()
    if industries is None and concepts is None and disk:
        _mem.update(data=disk, at=now)
        return disk
    data = {
        'day': datetime.now(SH).date().isoformat(),
        'fetched_at': datetime.now(SH).isoformat(),
        'source': 'youzi_industry_concept_fund',
        'industries': _shape(industries or [], 'industry'),
        'concepts': _shape(concepts or [], 'concept'),
    }
    if data['industries'] or data['concepts']:
        try:
            _write_disk(data)
        except OSError:
            pass
        _mem.update(data=data, at=now)
        return data
    return disk or data


def catalog():
    """同步读取已缓存目录（不联网）。"""
    if _mem['data']:
        return _mem['data']
    disk = _read_disk()
    if disk:
        _mem.update(data=disk, at=time.monotonic())
    return disk or {'day': None, 'industries': [], 'concepts': []}


async def ensure():
    return await refresh(False)


def find(name=None, kind=None):
    """按名称（或代码）在本地同花顺目录中**精确**查找板块；industry 优先，concept 次之。

    不做包含匹配：同花顺行业（光学光电子/电子化学品…）与页面上的申万一级行业名（电子/计算机…）
    不是同一套分类，包含匹配会把「电子」错配成「光学光电子」。找不到就返回 None，
    调用方用 `candidates()` 给出相近条目让用户确认。
    """
    cat = catalog()
    name = str(name or '').strip()
    if not name:
        return None
    pools = []
    if kind == 'concept':
        pools = [cat.get('concepts') or [], cat.get('industries') or []]
    elif kind == 'industry':
        pools = [cat.get('industries') or []]
    else:
        pools = [cat.get('industries') or [], cat.get('concepts') or []]
    for pool in pools:
        for item in pool:
            if item['name'] == name or item['code'] == name:
                return item
    return None


def candidates(name=None, kind=None, limit=12):
    """同花顺目录中与 name 名称相近的条目（供「没有该板块，是否指…」让用户选）。"""
    cat = catalog()
    text = str(name or '').strip()
    if not text:
        return []
    pools = [cat.get('industries') or []] + ([cat.get('concepts') or []] if kind != 'industry' else [])
    out = [item for pool in pools for item in pool if text in item['name'] or item['name'] in text]
    out.sort(key=lambda x: (0 if x['name'].startswith(text) else 1, len(x['name']), x['name']))
    return out[:limit]


def reset():
    _mem.update(at=0.0, data=None)
