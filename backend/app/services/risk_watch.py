"""复盘风险与两融：解禁限售 / 大股东减持 / 融资融券明细。

三个接口都是"最新快照"型（交易提示 / 风险预警），按交易日归档在 wb_evidence 里：
- trade_unlock、trade_margin_detail：每日 15:40 更新，只能取当天最新，历史日期不回填；
- risk_share_reduction：必须带 tradeDate + type（1 减持 / 2 大比例解禁 / 3 风险监控 /
  4 严重异动），按 type 分四次取，合并成一份带 type 字段的列表存。

上游没发布之前不假装在采：15:40 前返回 pending，并给出发布时间文案。
"""
import asyncio
import re
from datetime import datetime

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number, records, source_date
from app.services.data_evidence import SH, quote_time

RELEASE_TIMES = {'trade_unlock': '15:40', 'trade_margin_detail': '15:40', 'trade_daily_tips': '15:40'}
REDUCTION_TYPES = {'1': '股东减持', '2': '大比例解禁', '3': '风险监控', '4': '严重异动提醒'}
ALL = ('trade_unlock', 'risk_share_reduction', 'trade_margin_detail', 'trade_daily_tips')

# 今日交易提示里与股票相关的分组键（其余是基金分红/发行、沪深公告，不进个股风险页）。
TIPS_STOCK_KEYS = {
    'tp': '停牌',
    'zfssr': '转增上市',
    'gddh': '股东大会',
    'zqdjr': '债权登记',
    'gpgk': '交易公开信息',
    'fhjy': '分红交易',
    'cqcx': '恢复交易',
    'djr': '股票登记',
}

# "(301363) 美好医疗：2026年三季度分红…" —— 提取代码 / 名称 / 说明。
_TIPS_RE = re.compile(r'^\((\d{6})\)\s*([^：:]+?)\s*[：:]\s*(.+)$')


def _unlock_row(row):
    code = str(row.get('dm') or row.get('code') or '').strip()[:6]
    return dict(code=code, name=row.get('mc') or row.get('name') or '',
                unlock_date=source_date(row.get('rdate')) or None,
                shares_10k=number(row.get('ramount')), value_100m=number(row.get('rprice')),
                batch=number(row.get('batch')), notice_date=source_date(row.get('pdate')) or None)


def _reduction_row(row, kind):
    return dict(code=str(row.get('code') or row.get('dm') or '').strip()[:6],
                name=row.get('name') or row.get('mc') or '',
                type=int(kind) if str(kind).isdigit() else None,
                type_label=REDUCTION_TYPES.get(str(kind), ''),
                content=row.get('content') or '', time=row.get('time') or '')


def _margin_row(row):
    return dict(code=str(row.get('dm') or row.get('code') or '').strip()[:6],
                name=row.get('mc') or row.get('name') or '',
                date=source_date(row.get('t')) or None,
                financing_balance=number(row.get('rzye')), financing_buy=number(row.get('rzmre')),
                financing_repay=number(row.get('rzche')), short_volume=number(row.get('rqyl')),
                short_sell=number(row.get('rqmcl')), short_repay=number(row.get('rqchl')))


def _tips_rows(payload):
    """trade_daily_tips 是单条字典（t=日期 + 分组文本列表），元素 "(代码) 名称：说明"。

    只展开股票相关分组；基金分红/发行与沪深公告量过大且非个股风险，不进本页。
    """
    if not isinstance(payload, dict):
        return []
    out = []
    for key, label in TIPS_STOCK_KEYS.items():
        for text in payload.get(key) or []:
            m = _TIPS_RE.match(str(text))
            if m:
                out.append(dict(code=m.group(1), name=m.group(2).strip(),
                                kind=label, content=m.group(3).strip()))
    return out


def normalize(api, payload):
    if api == 'trade_unlock':
        return [_unlock_row(r) for r in records(payload)]
    if api == 'risk_share_reduction':
        rows = payload if isinstance(payload, list) else records(payload)
        out = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            out.append(_reduction_row(r, r.get('type') or 0))
        return out
    if api == 'trade_margin_detail':
        return [_margin_row(r) for r in records(payload)]
    if api == 'trade_daily_tips':
        return _tips_rows(payload)
    return []


def _released(api, now, day):
    """上游发布时钟：今天未到点就明确说 pending，不用空数据冒充。"""
    clock = RELEASE_TIMES.get(api)
    if not clock or day != now.date().isoformat():
        return True
    return now.strftime('%H:%M') >= clock


async def _stored(day):
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""SELECT api, status, payload, fetched_at, row_count
            FROM wb_evidence WHERE trade_date=:day AND api = ANY(:apis)"""),
            dict(day=day, apis=list(ALL)))).mappings().all()
    return {r['api']: dict(r) for r in rows}


async def _read_receipts(day):
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""SELECT DISTINCT ON(api) api, status, payload, fetched_at
            FROM wb_evidence_history WHERE trade_date=:day AND api = ANY(:apis)
            ORDER BY api, fetched_at DESC, id DESC"""),
            dict(day=day, apis=list(ALL)))).mappings().all()
    return {r['api']: dict(r) for r in rows}


async def _fetch(api, day):
    from app.liangmai.bucket import foreground_chart
    from app.liangmai.client import liangmai
    # 盘后全市场分钟回补会长期占着网关配额；这三个是点开就看的交互读，走前台优先级。
    token = foreground_chart.set(True)
    try:
        if api in ('trade_unlock', 'trade_margin_detail', 'trade_daily_tips'):
            return await liangmai.call(api, {}, ttl=30, timeout=30)
        # risk_share_reduction: type 必填，四次调用并发合并；任一次失败保留其余
        results = await asyncio.gather(*(
            liangmai.call(api, {'tradeDate': day, 'type': kind}, ttl=30, timeout=30)
            for kind in REDUCTION_TYPES), return_exceptions=True)
        merged, ok, message = [], False, ''
        for kind, result in zip(REDUCTION_TYPES, results):
            if isinstance(result, BaseException):
                continue
            if result.get('ok'):
                ok = True
                for row in records(result.get('data')):
                    merged.append({**row, 'type': kind})
            elif not message:
                message = result.get('msg') or ''
        return dict(ok=ok, data=merged, msg=message, _meta={})
    finally:
        foreground_chart.reset(token)


async def refresh(day, *, force=False):
    """按需取回当天三个接口；15:40 前（未发布）不调用上游。三个接口并发。"""
    from app.services.workbench import save_evidence
    now = datetime.now(SH)
    today = now.date().isoformat()
    if day != today:
        return  # 历史日期只在归档/回执里找，不回填
    receipts = await _stored(day)

    async def one(api):
        existing = receipts.get(api)
        if existing and existing.get('status') in ('ready', 'local') and not force:
            return
        if not _released(api, now, day):
            return
        result = await _fetch(api, day)
        payload = result.get('data')
        if api == 'risk_share_reduction' and isinstance(payload, list):
            # 合并后的行带上 type；归一化时按每行的 type 打标签
            payload = [dict(r, type=str(r.get('type') or '0')) for r in payload if isinstance(r, dict)]
        await save_evidence(api, day, dict(ok=bool(result.get('ok')), data=payload, msg=result.get('msg', ''),
                                           _meta=result.get('_meta') or {}))

    await asyncio.gather(*(one(api) for api in ALL), return_exceptions=True)


def _source_entry(api, receipt, day, now, *, history=False):
    """把一条回执翻成页面上的一句话状态。"""
    if receipt and receipt.get('status') in ('ready', 'local'):
        rows = normalize(api, receipt.get('payload'))
        return dict(api=api, status='ready', rows=len(rows), fetched_at=receipt['fetched_at'].astimezone(SH).isoformat()
                    if receipt.get('fetched_at') else None, items=rows, history=history)
    if receipt and receipt.get('status') == 'empty':
        return dict(api=api, status='empty', rows=0, fetched_at=None, items=[],
                    reason='上游本次没有该日样本')
    if not _released(api, now, day):
        clock = RELEASE_TIMES[api]
        return dict(api=api, status='pending', rows=0, items=[],
                    reason=f'上游 {clock} 后更新，今日尚未发布')
    if receipt and receipt.get('status') == 'error':
        return dict(api=api, status='error', rows=0, items=[], reason='上游调用失败，稍后重试')
    if day == now.date().isoformat():
        return dict(api=api, status='missing', rows=0, items=[], reason='今日尚未采集')
    return dict(api=api, status='missing', rows=0, items=[],
                reason='该接口只提供最新快照，历史日期无归档')


async def read(day, *, refresh_now=True):
    now = datetime.now(SH)
    if refresh_now:
        try:
            await refresh(day)
        except Exception:  # noqa: BLE001 — 采集失败也要把已归档部分返回给页面
            pass
    stored = await _stored(day)
    if not stored:
        stored = await _read_receipts(day)
    sources = [_source_entry(api, stored.get(api), day, now) for api in ALL]
    by = {s['api']: s for s in sources}
    reductions = by['risk_share_reduction'].get('items') or []
    grouping = {k: [r for r in reductions if str(r.get('type')) == k] for k in REDUCTION_TYPES}
    margin_rows = by['trade_margin_detail'].get('items') or []
    margin_dates = sorted({r['date'] for r in margin_rows if r.get('date')})
    tips_rows = by['trade_daily_tips'].get('items') or []
    return dict(day=day, sources=[{k: v for k, v in s.items() if k != 'items'} for s in sources],
                unlock=by['trade_unlock'].get('items') or [],
                reductions=grouping,
                reduction_labels=REDUCTION_TYPES,
                margin=margin_rows,
                margin_row_date=margin_dates[-1] if margin_dates else None,
                tips=tips_rows,
                tips_labels=TIPS_STOCK_KEYS,
                notes=['解禁限售为当前交易日前后约 15 天的窗口，日期是解禁日不是交易日',
                       '大股东减持按类型分组（1 减持 / 2 大比例解禁 / 3 风险监控 / 4 严重异动）',
                       '融资融券明细描述的是上一交易日，t 字段为数据日期',
                       '交易提示只收录停牌/转增/股东大会/分红/登记等股票相关事项；基金与沪深公告不在本页']) 
