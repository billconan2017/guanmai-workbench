"""实盘接口面（/api/live）：只看盘中与当前交易日，绝不返回盘后面板。

与 /api/review 真正分开：
- 这里只有 session / 快照 / 竞价轮询 / 模拟账户 / 分时 / 五档 / 盘中情绪 等
  随行情变化（分钟级）的读与显式触发；
- 盘后面板（龙虎榜、资金流向、涨停日记、复盘报告、历史回溯、次日备选）
  一律不在本模块注册，调用会得到 404，需要走 /api/review。
- live 的 `screen` 只接受 phase=pre|live（review 在 /api/review/screen）。
"""
import re
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.routers import workbench as wb
from app.services.data_evidence import SH

router = APIRouter(prefix='/api/live', tags=['live'])


@router.get('/session')
async def session():
    return await wb.market_session()


@router.get('/market-feed-status')
async def market_feed_status():
    return await wb.market_feed_status()


@router.get('/entry-checks/status')
async def entry_check_status(code: str | None = Query(None,pattern=r"^[0-9]{6}$")):
    return await wb.entry_check_status(code)


@router.post('/market-feed-retry')
async def market_feed_retry():
    return await wb.market_feed_retry()


@router.get('/screen')
async def screen(day: date | None = None, phase: Literal['pre', 'live'] = 'live',
                 mode: Literal['short', 'trend'] = 'short',
                 view: Literal['full', 'summary', 'table', 'industry', 'stock'] = 'full',
                 code: str | None = Query(None, pattern=r'^\d{6}$'),
                 since_rows: str | None = Query(None, pattern=r'^[a-f0-9]{64}$')):
    return await wb.screen(day=day, phase=phase, mode=mode, view=view,
                           code=code, since_rows=since_rows)


@router.get('/mood-snapshot')
async def mood_snapshot(day: date):
    return await wb.mood_snapshot(day)


@router.get('/intraday-monitor')
async def intraday_monitor(day: date):
    return await wb.intraday_monitor(day)


@router.get('/capital-flow')
async def capital_flow(day: date):
    return await wb.capital_flow(day)


@router.get('/intraday-status')
async def intraday_panel_status(day: date | None = None):
    return await wb.intraday_panel_status(day)


@router.get('/live-quote/{code}')
async def live_quote(code: str, day: date | None = None):
    return await wb.viewed_live_quote(code, day)


@router.get('/intraday/{code}')
async def intraday(code: str, day: date, refresh: bool = False):
    return await wb.intraday(code, day, refresh)


@router.get('/five/{code}')
async def five(code: str, day: date | None = None):
    """量脉 market_five 五档盘口（瞬时快照，仅当天）。"""
    if not re.fullmatch(r'\d{6}', code):
        raise HTTPException(422, '证券代码需为六位数字')
    from app.services.five_level import local as read
    return await read(code, day.isoformat() if day else None)


@router.get('/indicator/{code}')
async def indicator(code: str, day: date | None = None):
    """量脉 market_indicator 单股技术指标（量比/涨速/N日涨幅换手，瞬时快照，仅当天）。"""
    if not re.fullmatch(r'\d{6}', code):
        raise HTTPException(422, '证券代码需为六位数字')
    from app.services.indicator import local as read
    return await read(code, day.isoformat() if day else None)


@router.get('/auction-poll')
async def auction_poll(day: date):
    return await wb.auction_poll_day(day)


@router.get('/auction-recheck')
async def auction_recheck(day: date):
    return await wb.auction_recheck_day(day)


@router.post('/auction-poll/{day}/final-check')
async def auction_poll_final_check(day: date):
    return await wb.auction_poll_final_check(day)


@router.get('/auction-curve/{code}')
async def auction_curve(code: str, day: date):
    """集合竞价分时（09:15–09:25），来自量脉逐笔的真实撮合价。"""
    if not re.fullmatch(r'\d{6}', code):
        raise HTTPException(422, '证券代码需为六位数字')
    from app.services import auction_curve as ac
    from app.services.panel_delivery import deliver
    today=datetime.now(SH).date()
    if day>today:
        raise HTTPException(422,'不能读取未来日期')
    return await deliver('auction-curve',[code,day],lambda:ac.read(code,day.isoformat()),
                         wait=True,ttl=86400 if day<today else 15)


@router.get('/simulation-account')
async def simulation_account(day: date | None = None, compact: bool = False, active: bool = False):
    return await wb.simulation_account(day, compact, active)


@router.get('/execution-ledger')
async def execution_ledger():
    return await wb.execution_ledger()


@router.get('/trend-workspace')
async def trend_workspace(day: date, refresh: bool = False):
    return await wb.trend_workspace(day, refresh)


@router.get('/trend-paths/{code}')
async def trend_paths(code: str, signal_day: date, through: date):
    return await wb.trend_paths(code, signal_day, through)


@router.post('/trend-plans')
async def trend_plan(body: wb.TrendPlan):
    return await wb.trend_plan(body)


@router.get('/quote-search')
async def quote_search(day: date, q: str = Query(min_length=1, max_length=32)):
    return await wb.quote_search(day, q)


@router.get('/market-minute-industries')
async def market_minute_industries(day: date, indices: bool = False):
    return await wb.market_minute_industries(day, indices)


@router.get('/tick-pulse')
async def tick_pulse(day: date, asof: datetime):
    return await wb.tick_pulse(day, asof)


@router.get('/session-watch')
def session_watch():
    return wb.session_watch()


@router.get('/paper-observer')
async def paper_observer():
    return await wb.paper_observer()


@router.get('/shadow-account')
def shadow_account(day: date | None = None):
    return wb.shadow_account(day)


@router.get('/feed-cadence')
async def feed_cadence(day: date | None = None,
                       start: str | None = Query(None, pattern=r'^\d\d:\d\d$'),
                       end: str | None = Query(None, pattern=r'^\d\d:\d\d$')):
    return await wb.feed_cadence(day, start, end)


# 实盘面补齐：盘中才有意义的读与显式触发，以及两面共用的读模型。
from app.routers.surface import mount  # noqa: E402

mount(router, [
    'chart-feed-status', 'chart-watch', 'collect', 'jobs/{job_id}', 'minute-watch',
    'automation', 'automation/tick',
    # 共享读模型：实盘也读，按当日实时口径
    'simulation-account', 'shadow-account', 'chart-period/{code}', 'chart-warm/{code}',
    'snapshot/{day}', 'classify/{day}', 'breadth/{day}', 'kline/{code}',
    'quote-search', 'market-minute-industries', 'feed-cadence', 'paper-observer',
    # 盘中盘后都会读的面板/清单：实盘按当日实时口径
    'auction-review', 'execution-desk', 'market-mood', 'plans', 'terminal-evidence/{code}',
    'fuyao/status', 'fuyao/daily/{code}', 'fuyao/{kind}',
    'chart-overlay', 'index-chart', 'index-strip', 'sector-catalog', 'sector-kline',
])
