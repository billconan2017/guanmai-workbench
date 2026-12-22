"""复盘接口面（/api/review）：只服务盘后回看与历史，不接受实盘轮询。

与 /api/live 真正分开：
- 这里只读已归档的面板、复盘报告、龙虎榜、资金流向、涨停日记、历史回溯、
  次日备选、数据质量门；`screen` 固定 phase=review（只看已定格的盘后结果）；
- 盘中实时接口（market-feed、live-quote、intraday、five 五档、模拟账户盘中
  推进）不在本模块注册，调用会得到 404，需要走 /api/live。
"""
from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from app.routers import workbench as wb
from app.services.data_evidence import SH

router = APIRouter(prefix='/api/review', tags=['review'])


@router.get('/trading-calendar')
async def trading_calendar():
    # Read the exchange calendar from storage once on unanchored review links.
    # This is not a live feed or a request to refresh the calendar upstream.
    return await wb.market_session()


@router.get('/screen')
async def screen(day: date | None = None,
                 mode: Literal['short', 'trend'] = 'short',
                 view: Literal['full', 'summary', 'table', 'industry', 'stock'] = 'full',
                 code: str | None = Query(None, pattern=r'^\d{6}$'),
                 since_rows: str | None = Query(None, pattern=r'^[a-f0-9]{64}$')):
    """盘后复盘视角的筛选：phase 固定 review，不接受 pre/live。"""
    return await wb.screen(day=day, phase='review', mode=mode, view=view,
                           code=code, since_rows=since_rows)


@router.get('/daily-review')
async def daily_review(day: date):
    return await wb.daily_review(day)


@router.get('/lhb-daily')
async def lhb_daily(day: date):
    return await wb.lhb_daily(day)


@router.get('/mood-snapshot')
async def mood_snapshot(day: date):
    return await wb.mood_snapshot(day)


@router.get('/capital-flow')
async def capital_flow(day: date):
    return await wb.capital_flow(day)


@router.get('/auction-review')
async def auction_review(day: date):
    return await wb.auction_review(day)


@router.get('/limit-diary')
async def limit_diary(day: date, window: int = 10):
    return await wb.limit_diary(day, window)


@router.get('/limit-diary/validation')
async def diary_validation(day: date, source: Literal['archive', 'diary'] = 'archive',
                           mode: Literal['auction', 'open'] = 'open'):
    return await wb.diary_validation(day, source, mode)


@router.get('/concept-evidence')
async def concept_evidence(day: date):
    return await wb.concept_evidence(day)


@router.get('/sector-evolution')
async def sector_evolution(day: date, window: int = 10,
                           kind: Literal['industry', 'concept', 'auction', 'concept_ths', 'concept_prior'] = 'industry',
                           key: str | None = Query(None, min_length=1, max_length=96)):
    return await wb.sector_evolution(day, window, kind, key)


@router.get('/sector-members')
async def sector_members(day: date, kind: Literal['auction', 'concept', 'industry'],
                         code: str = Query(pattern=r'^(?:[0-9]{6,8}|BK[0-9]{4,8})$')):
    return await wb.sector_members(day, kind, code)


@router.get('/history/{code}')
async def history(code: str, day: date, view: Literal['signal', 'latest'] = 'signal',
                  refresh: bool = False):
    return await wb.history(code, day, view, refresh)


@router.get('/preparation')
async def preparation(day: date):
    return await wb.preparation(day)


@router.post('/preparation/plans')
async def freeze_preparation(body: wb.Plan):
    return await wb.freeze_preparation(body)


@router.get('/plans')
async def plans(day: date, view: Literal['full', 'codes'] = 'full'):
    return await wb.plans(day, view)


@router.post('/plans')
async def add_plan(body: wb.Plan):
    return await wb.add_plan(body)


@router.get('/readiness')
async def readiness(day: date):
    return await wb.readiness(day)


@router.get('/interface-audit')
def interface_audit(progress_only: bool = False):
    return wb.interface_audit(progress_only)


@router.get('/data-catalog')
async def data_catalog():
    return await wb.data_catalog()


@router.post('/data-query')
async def data_query(body: wb.DataQuery):
    return await wb.data_query(body)


@router.get('/data-quality-gate')
def data_quality_gate(day: date):
    from app.routers.minute_watch import data_quality_gate as view
    return view(day)


@router.get('/candidate-basis')
async def candidate_basis(target_day: date):
    return await wb.candidate_basis(target_day)


@router.get('/execution-desk')
async def execution_desk(day: date):
    return await wb.execution_desk(day)


@router.get('/trade-attribution')
async def trade_attribution(day: date):
    return await wb.trade_attribution(day)


@router.get('/holdout-comparison')
async def holdout_comparison(day: date):
    return await wb.holdout_comparison(day)


@router.get('/strategy-evidence')
async def strategy_evidence():
    return await wb.strategy_evidence()


@router.get('/market-mood')
async def market_mood(day: date):
    return await wb.market_mood(day)


@router.get('/leader-first-yin')
async def leader_first_yin(day: date):
    return await wb.leader_first_yin(day)


@router.get('/legacy-research')
def legacy_research(day: date):
    return wb.legacy_research(day)


@router.get('/integration-status')
def integration_status(day: date):
    return wb.integration_status(day)


@router.get('/history-study')
async def history_study():
    return await wb.history_study()


@router.get('/recent-replay')
async def recent_replay():
    return await wb.recent_replay()


@router.get('/archive-segments')
def archive_segments():
    return wb.archive_segments()


@router.get('/legacy-portfolio')
def legacy_portfolio():
    return wb.legacy_portfolio()


@router.get('/legacy-replay')
def legacy_replay():
    return wb.legacy_replay()


@router.get('/primary-replay')
def primary_replay():
    return wb.primary_replay()


@router.get('/experiment-lab')
async def experiment_lab(day: date):
    return await wb.experiment_lab(day)


@router.get('/terminal-evidence/{code}')
async def terminal_evidence(code: str, day: date):
    return await wb.terminal_evidence(code, day)


@router.get('/risk-watch')
async def risk_watch(day: date, refresh: bool = True):
    """解禁限售 / 大股东减持 / 融资融券明细（复盘侧风险与两融）。"""
    from app.services import risk_watch as service
    if refresh:
        from app.services.panel_delivery import schedule
        schedule('risk-watch',[day],lambda:service.refresh(day.isoformat()),ttl=300)
    return await service.read(day.isoformat(), refresh_now=False)


# 复盘面补齐：盘后归档面板、研究/回溯/数据管理，以及两面共用的读模型。
from app.routers.surface import mount  # noqa: E402

mount(router, [
    # 共享读模型：复盘按所选日期只读
    'simulation-account', 'shadow-account', 'chart-period/{code}', 'chart-warm/{code}',
    'snapshot/{day}', 'classify/{day}', 'breadth/{day}', 'kline/{code}',
    'quote-search', 'market-minute-industries', 'feed-cadence', 'paper-observer',
    'fuyao/status', 'fuyao/daily/{code}', 'fuyao/{kind}',
    'chart-overlay', 'index-chart', 'index-strip', 'sector-catalog', 'sector-kline',
    # 盘后研究、回溯与数据管理
    'auction-coverage-audit', 'blogger-review', 'context-hold-study', 'context-timeline-replay',
    'daily-backfill', 'daily-backfill-progress', 'data-quality-gate.csv', 'data-sample/{api}',
    'entry-filter-audit', 'evolved-research', 'evolved-v2', 'exit-study', 'expanded-strategy-sample',
    'extended-holds-v6', 'five-day-exits', 'gateway-opening-budget', 'history-coverage/{code}',
    'hot-sector-exits', 'limit-lhb-iteration', 'market-confirm-v3', 'market-minute-coverage',
    'minute-anomalies', 'morning-setup-audit', 'portfolio-v4', 'qfq-history-status',
    'research-factor', 'sample-iteration', 'short-monthly-v5', 'storage-management',
    'strategy-brief', 'strategy-walkforward',
])
