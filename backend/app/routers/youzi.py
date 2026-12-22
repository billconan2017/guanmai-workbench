"""柚子实时接口（月租套餐 a0051）只读路由：实盘面与复盘面各挂一份，同一套口径。

日级页面只读本地收件；长尾查询的补齐由后台采集任务处理。
"""
import asyncio
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from app.services.data_evidence import SH
from app.services import panel_delivery as panels
from app.youzi import market as mkt
from app.youzi import local_panels
from app.youzi import service as svc
from app.youzi.client import youzi


def _references(day, daily):
    """Only offer dated links. Never fabricate full-market fields from a sample."""
    from app.services import fuyao_panels, fuyao_daily
    available = {}
    for kind in (('limit_up',) if daily else ('auction', 'benchmark')):
        panel = fuyao_panels.read(kind, day)
        if panel['status'] in ('ready', 'partial') and panel['count']:
            available[kind] = panel['count']
    info = {'day': day, 'source': 'fuyao', 'available': available}
    if daily:
        try:
            manifest = fuyao_daily.status()
            if manifest.get('last_day') and manifest.get('status') in ('ready', 'partial'):
                info['daily_archive_end'] = manifest['last_day']
        except (OSError, ValueError, KeyError):
            pass
    return info


async def _access_note(body, day, *, daily=False):
    result = {**body, 'source_access': youzi.access(mkt.DAILY_ALL_PATH if daily else svc.AUCTION_PATH)}
    if body.get('status') != 'ready':
        result['independent_reference'] = await asyncio.to_thread(_references, day, daily)
    return result


def _routes(router: APIRouter):
    @router.get('/status')
    async def status():
        usage = youzi.usage()
        return {'configured': youzi.configured(), 'base': youzi.base,
                'access': {'auction': youzi.access(svc.AUCTION_PATH),
                           'daily': youzi.access(mkt.DAILY_ALL_PATH),
                           'limit_pool': youzi.access(svc.LIMIT_PATH)},
                'note': '柚子实时接口（月租套餐 a0051，按月订阅不按次扣费）；key 只在服务端配置，不回显。',
                'billing': 'monthly', 'plan': 'a0051',
                # 仅作观测：本服务进程今日发起的远程调用次数（不代表额度）。
                'calls_today': usage.get('remote_calls', 0), 'calls_day': usage.get('day'),
                'calls_by_path': usage.get('by_path', {}),
                'endpoints': ['status', 'auction-snapshot', 'sector-kline', 'fund-1min', 'limit-pool',
                              'industry-map', 'market-daily', 'limit-prices', 'minute', 'stock-kline',
                              'bid-ask', 'fund-daily', 'news', 'code-name', 'trading-days', 'sector-fund']}

    @router.get('/auction-snapshot')
    async def auction_snapshot(day: date | None = None, refresh: bool = False,
                               limit: int = Query(0, ge=0, le=6000)):
        target = (day or datetime.now(SH).date()).isoformat()
        if target > datetime.now(SH).date().isoformat():
            raise HTTPException(422, '不能读取未来交易日')
        # The scheduled collector owns remote acquisition. Even refresh only
        # reloads the archived receipt; a page visit never spends either quota.
        body = await svc.auction_snapshot(target, refresh=False)
        if limit and body.get('rows') and len(body['rows']) > limit:
            body = {**body, 'rows': body['rows'][:limit], 'rows_truncated': len(body['rows'])}
        return await _access_note(body, target)

    @router.get('/sector-kline')
    async def sector_kline(code: str = Query(pattern=r'^\d{6}(?:\.(?:TI|BK))?$'),
                           period: Literal['1', '5', '15', '30', '60', '1d', 'W', 'M'] = '1',
                           days: int = Query(10, ge=1, le=500), adjust: int = Query(0, ge=0, le=2)):
        rows = await panels.sector(code,period,days,str(adjust))
        return rows

    @router.get('/fund-1min')
    async def fund_1min(codes: str = Query(pattern=r'^\d{6}(?:\|\d{6}){0,19}$'),
                        day: date | None = None, local_only: bool = False):
        target = (day or datetime.now(SH).date()).isoformat()
        if target > datetime.now(SH).date().isoformat():
            raise HTTPException(422, '不能读取未来交易日')
        if target<datetime.now(SH).date().isoformat():
            return await svc.fund_1min(codes.split('|'),day=target)
        requested = codes.split('|')
        now = datetime.now(SH)
        try:
            local = await svc.local_fund_1min(requested, now)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('读取分钟资金失败 (%s)', type(exc).__name__)
            local = None
        if local_only:
            # Passive card refreshes must neither queue nor consume upstream requests.
            return local or dict(day=target, ok=False, source='youzi', status='missing',
                                 series={}, codes=[], stale=True, reason='当日分钟资金尚未收到')
        if local and not local['stale']:
            return local
        body = await panels.deliver('fund-1min', [codes,target],
                                    lambda:svc.fund_1min(requested,day=target), ttl=60)
        if body.get('series'):
            window = svc.funding_window(body['series'], requested, datetime.now(SH))
            if not window['stale'] and body.get('source_date') == target:
                return {**body, **window}
            body = {**body, **window, 'status':'partial', 'stale':True, 'reason':'仅有过期资金，等待更新'}
        if local:
            return {**local, 'refreshing':body.get('refreshing', body.get('status')=='warming'),
                    'reason':'资金收件不全或过期，等待更新'}
        return body

    @router.get('/limit-pool')
    async def limit_pool(kind: Literal['zt', 'dt', 'zb'] = 'zt',
                         day: date | None = None, current: int = Query(1, ge=0, le=1)):
        today=datetime.now(SH).date()
        selected=day or today
        if selected>today:
            raise HTTPException(422,'不能读取未来日期')
        current=current if selected==today else 0
        return await panels.deliver('limit-pool',[kind,selected,current],
            lambda:svc.limit_pool(kind,selected.isoformat(),str(current)),ttl=30 if selected==today else 86400)

    @router.get('/industry-map')
    async def industry_map(refresh: bool = False):
        return await local_panels.industry_map()

    # ---- 第三批：行情类（全市场日K/分钟/盘口/资金/资讯/目录/交易日） ----

    @router.get('/market-daily')
    async def market_daily(day: date | None = None, refresh: bool = False,
                           limit: int = Query(0, ge=0, le=6000)):
        target = (day or datetime.now(SH).date()).isoformat()
        if target > datetime.now(SH).date().isoformat():
            raise HTTPException(422, '不能读取未来交易日')
        body = await local_panels.market_daily(target)
        if limit and body.get('rows') and len(body['rows']) > limit:
            body = {**body, 'rows': body['rows'][:limit], 'rows_truncated': len(body['rows'])}
        return await _access_note(body, target, daily=True)

    @router.get('/limit-prices')
    async def limit_prices(day: date | None = None):
        target = (day or datetime.now(SH).date()).isoformat()
        if target > datetime.now(SH).date().isoformat():
            raise HTTPException(422, '不能读取未来交易日')
        return await local_panels.limit_prices(target)

    @router.get('/minute')
    async def minute(codes: str = Query(pattern=r'^(?:[0-9]{6}|[012]\.[0-9]{6})(?:\|(?:[0-9]{6}|[012]\.[0-9]{6})){0,19}$'),
                     period: Literal['1', '5', '15', '30', '60', '120'] = '1',
                     day: date | None = None):
        target=(day or datetime.now(SH).date()).isoformat()
        return await panels.deliver('minute',[codes,period,target],
            lambda:mkt.minute(codes.split('|'),period,target),ttl=60,wait=True)

    @router.get('/stock-kline')
    async def stock_kline(codes: str = Query(pattern=r'^(?:[0-9]{6}|[012]\.[0-9]{6})(?:\|(?:[0-9]{6}|[012]\.[0-9]{6})){0,9}$'),
                          period: Literal['1', '5', '15', '30', '60', '1d', 'W', 'M'] = '1d',
                          start: date | None = None, end: date | None = None,
                          adjust: int = Query(0, ge=0, le=2),
                          ty: Literal['个股', 'etf', 'lof', '指数'] = '个股'):
        return await panels.deliver('stock-kline',[codes,period,start,end,adjust,ty],
            lambda:mkt.stock_kline(codes.split('|'), period,
                                     start.isoformat() if start else None,
                                     end.isoformat() if end else None, str(adjust), ty),ttl=600,wait=True)

    @router.get('/bid-ask')
    async def bid_ask(codes: str = Query(pattern=r'^[0-9]{6}(?:\|[0-9]{6}){0,19}$')):
        return await panels.deliver('bid-ask',[codes,datetime.now(SH).date()],
            lambda:mkt.bid_ask(codes.split('|')),ttl=10)

    @router.get('/fund-daily')
    async def fund_daily(day: date | None = None, refresh: bool = False,
                         limit: int = Query(0, ge=0, le=6000)):
        target = (day or datetime.now(SH).date()).isoformat()
        if target > datetime.now(SH).date().isoformat():
            raise HTTPException(422, '不能读取未来交易日')
        body = await local_panels.fund_daily(target)
        if limit and body.get('rows') and len(body['rows']) > limit:
            body = {**body, 'rows': body['rows'][:limit], 'rows_truncated': len(body['rows'])}
        return body

    @router.get('/news')
    async def news(day: date | None = None, limit: int = Query(100, ge=0, le=500)):
        if day and day > datetime.now(SH).date():
            raise HTTPException(422, '不能读取未来日期')
        return await local_panels.news(day.isoformat() if day else None, limit)

    @router.get('/code-name')
    async def code_name(ty: Literal['个股', '指数', 'etf', '可转债', '行业概念', '细分行业', '特殊板块', '地域板块'] = '个股',
                        refresh: bool = False):
        return await local_panels.code_names(ty)

    @router.get('/trading-days')
    async def trading_days(refresh: bool = False):
        return await local_panels.trading_days()

    @router.get('/sector-fund')
    async def sector_fund(kind: Literal['industry', 'concept'] = 'industry', day: date | None = None,
                          refresh: bool = False):
        target = (day or datetime.now(SH).date()).isoformat()
        if target > datetime.now(SH).date().isoformat():
            raise HTTPException(422, '不能读取未来交易日')
        return await local_panels.sector_fund(kind, target)
    return router


router = _routes(APIRouter(prefix='/api/live/youzi', tags=['youzi']))
review_router = _routes(APIRouter(prefix='/api/review/youzi', tags=['youzi-review']))
