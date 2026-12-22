from datetime import date, datetime
from typing import Literal
from fastapi import APIRouter, Query, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import text
import json
from app.database import engine
from app.services import workbench as service
from app.services.data_evidence import SH

router=APIRouter(prefix='/api/workbench',tags=['workbench'])

async def _market_panel(name: str, day: date):
    from app.chart_feed.market_snapshots import get_panel
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能读取未来交易日')
    body=await get_panel(name,day.isoformat())
    return {'as_of':(body.get('source_window') or {}).get('at') or body.get('updated_at'),
            'src_chain':['snapshots',name],**body}


@router.get('/fuyao/status')
def fuyao_status(day: date):
    from app.chart_feed.fuyao_jobs import status
    return status(day.isoformat())


@router.get('/fuyao/daily/{code}')
def fuyao_history(code: str, start: date | None = None, end: date | None = None,
                  limit: int = Query(default=3000, ge=1, le=5000)):
    from app.services.fuyao_daily import history
    try:
        data = history(code, start, end, limit)
    except ValueError:
        raise HTTPException(422, '请核对股票代码和起止日期') from None
    items = data['items']
    return {**data, 'period':'day', 'archive_selected':True, 'through_day':items[-1]['t'] if items else None,
            'start':items[0]['t'] if items else None, 'end':items[-1]['t'] if items else None}


@router.get('/fuyao/{kind}')
def fuyao_reference(kind: Literal['auction','benchmark','limit_up'], day: date):
    from app.services.fuyao_panels import read
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能读取未来交易日')
    result = read(kind, day.isoformat())
    return {**result, 'src_chain':['fuyao',kind], 'as_of':result['received_at']}


@router.get('/quote-search')
async def quote_search(day: date, q: str = Query(min_length=1, max_length=32)):
    from app.services.quote_search import search
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能查询未来名册')
    return await search(day.isoformat(), q)


@router.get('/lhb-daily')
async def lhb_daily(day: date):
    from app.services import trader_styles
    body = await _market_panel('lhb-daily', day)
    return trader_styles.annotate(body)


@router.get('/entry-checks/status')
async def entry_check_status(code: str | None = Query(None,pattern=r"^[0-9]{6}$")):
    from asyncio import to_thread
    from app.services.entry_preflight import status
    return await to_thread(status, code)


@router.get('/intraday-status')
async def intraday_panel_status(day: date|None=None):
    from app.chart_feed.market_snapshots import intraday_status
    return await intraday_status(day.isoformat() if day else None)


@router.get('/sector-members')
async def sector_members(day: date, kind: Literal['auction','concept','industry'],
                         code: str = Query(pattern=r'^(?:[0-9]{6,8}|BK[0-9]{4,8})$')):
    from asyncio import to_thread
    from app.chart_feed.sector_members import get_members
    if day > datetime.now(SH).date() or (kind == 'auction') != code.isdigit():
        raise HTTPException(422, '交易日或板块标识不匹配')
    return await to_thread(get_members, day.isoformat(), kind, code)


@router.get('/capital-flow')
async def capital_flow(day: date):
    return await _market_panel('capital-flow', day)


@router.get('/market-minute-industries')
async def market_minute_industries(day: date, indices: bool = False):
    from app.services.minute_industries import report
    if day > datetime.now(SH).date():
        raise HTTPException(422,'不能读取未来交易日')
    if indices:
        from app.services.index_charts import index_strip_local
        return {**await report(day.isoformat()), 'indices': await index_strip_local(day.isoformat())}
    return await report(day.isoformat())


@router.get('/auction-recheck')
async def auction_recheck_day(day: date):
    """Late receipts are diagnostic only, never a revision of the frozen decision."""
    from app.services.auction_recheck import report
    return await report(day.isoformat())


@router.get('/auction-poll')
async def auction_poll_day(day: date):
    """Read-only day record: the frozen 20+20+10 universe with its reproducible
    order, the per-round receipts and both independent checks."""
    async with engine.connect() as c:
        row = (await c.execute(text("""SELECT trade_date, codes, groups, provenance, state,
            started_at, stopped_at, rounds, backoff_count, cadence,
            final_verification, official_verification
            FROM wb_auction_poll_days WHERE trade_date=:d"""), {'d': day.isoformat()})).mappings().first()
        rounds = (await c.execute(text("""SELECT round, started_at, received_at, cadence, ok,
            code, received_count, missing_codes, source_fresh_count, price_valid_count,
            fields_valid_total, rate_error, timeout, remote_calls, elapsed_ms,
            (SELECT count(*) FROM jsonb_each(per_code) m
             WHERE m.value->>'source_fresh'='true' AND m.value->>'price_valid'='true')
                AS fresh_priced_count,
            (SELECT count(*) FROM jsonb_each(per_code) m
             WHERE m.value->>'usable'='true' AND m.value->>'repeated'='false'
               AND jsonb_typeof(m.value->'values'->'v')='number'
               AND m.value->'values'->'v' > CAST('0' AS jsonb)) AS advancing_volume_count,
            (SELECT count(*) FROM jsonb_each(per_code) m
             WHERE m.value ? 'batch_received_at') AS clocked_count
            FROM wb_auction_poll_rounds WHERE trade_date=:d ORDER BY round"""),
            {'d': day.isoformat()})).mappings().all()
    if not row:
        raise HTTPException(404, '该交易日没有竞价轮记录')
    observations = [dict(r) for r in rounds]
    for r in observations:
        if not r['clocked_count'] or r['clocked_count'] != r['received_count']:
            # Old aggregate rows have no batch clock. Never infer strict receipts.
            r['advancing_volume_count'] = None
    size = len(row['codes'])
    return dict({k: row[k] for k in row.keys()},
                rounds=observations,
                receipt_quality=dict(requested_per_round=size,
                    received_all=sum(r['received_count']==size for r in observations),
                    fresh_all=sum(r['source_fresh_count']==size for r in observations),
                    fresh_priced_all=sum(r['fresh_priced_count']==size for r in observations),
                    clocked_rounds=sum(r['advancing_volume_count'] is not None for r in observations),
                    advancing_volume_all=sum(r['advancing_volume_count']==size for r in observations)
                        if any(r['advancing_volume_count'] is not None for r in observations) else None),
                checked_definition='真实可比对数（两边都有价才计入），缺价按 code+reason 明示')


@router.post('/auction-poll/{day}/final-check')
async def auction_poll_final_check(day: date):
    """Re-run the post-close official cross-check once the day's official open
    price has landed. Read-only against stored data; issues no provider request
    and never starts an ordinary round."""
    from app.services import auction_poll as ap
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能核验未来交易日')
    async with engine.connect() as c:
        row = (await c.execute(text("""SELECT codes FROM wb_auction_poll_days
            WHERE trade_date=:d"""), {'d': day.isoformat()})).mappings().first()
    if not row:
        raise HTTPException(404, '该交易日没有竞价轮记录')
    result = await ap.verify_official_close(day.isoformat(), list(row['codes']))
    async with engine.begin() as c:
        await c.execute(text("""UPDATE wb_auction_poll_days
            SET official_verification=CAST(:v AS JSONB) WHERE trade_date=:d"""),
            dict(d=day.isoformat(), v=json.dumps(result, ensure_ascii=False)))
    return result


@router.get('/auction-review')
async def auction_review(day: date):
    from asyncio import to_thread
    from app.chart_feed.sector_members import late_boards
    body = await _market_panel('auction-review', day)
    extras = await to_thread(late_boards, day.isoformat(), body.get('sectors', []))
    return {**body, 'late_sectors': extras} if extras else body


@router.get('/mood-snapshot')
async def mood_snapshot(day: date):
    return await _market_panel('mood-snapshot', day)


@router.get('/intraday-monitor')
async def intraday_monitor(day: date):
    return await _market_panel('intraday-monitor', day)


@router.get('/trend-workspace')
async def trend_workspace(day:date,refresh:bool=False):
    from app.services.trend_workspace import report
    try:return await report(day.isoformat(),refresh)
    except ValueError as exc:raise HTTPException(422,str(exc))

class TrendPlan(BaseModel):
    model_config=ConfigDict(extra='forbid')
    day:date
    code:str=Field(pattern=r'^\d{6}$')

@router.post('/trend-plans')
async def trend_plan(body:TrendPlan):
    from app.services.trend_workspace import report,VERSION
    try:result=await report(body.day.isoformat())
    except ValueError as exc:raise HTTPException(422,str(exc))
    row=next((r for r in result['rows'] if r['code']==body.code and r['state']=='candidate'),None)
    if not row:raise HTTPException(409,'当前日期未通过趋势结构核验，不能冻结为候选')
    frozen={'rule_version':VERSION,'row':row,'origin':'research_reconstruction','signal_date':result['cutoff'],'rules':result['rules']}
    async with engine.begin() as c:
        saved=(await c.execute(text("INSERT INTO wb_plans(trade_date,code,name,mode,phase,note,evidence) VALUES(:d,:code,:name,'trend','review',:note,CAST(:e AS JSONB)) ON CONFLICT DO NOTHING RETURNING id"),
            {'d':body.day.isoformat(),'code':body.code,'name':row['name'],'note':'趋势结构观察；未产生模拟成交或真实委托','e':json.dumps(frozen,ensure_ascii=False)})).scalar()
    return {'created':bool(saved),'message':'已冻结趋势结构观察' if saved else '已有趋势观察，保留原始依据'}

@router.get('/trend-paths/{code}')
async def trend_paths(code:str,signal_day:date,through:date):
    import asyncio
    from app.services.trend_workspace import price_paths
    from app.services.market_session import stored_calendar
    if len(code)!=6 or not code.isdigit() or signal_day>through or through>datetime.now(SH).date():raise HTTPException(422,'代码或日期无效')
    return await asyncio.to_thread(price_paths,code,signal_day.isoformat(),through.isoformat(),await stored_calendar())

@router.get('/live-quote/{code}')
async def viewed_live_quote(code:str,day:date | None=None):
    from app.services.viewed_quote import local as get
    if len(code)!=6 or not code.isascii() or not code.isdigit():
        raise HTTPException(422,'证券代码须为六位数字')
    return await get(code,day.isoformat() if day else None)


@router.get('/session')
async def market_session():
    from app.services.market_session import status
    return await status()

@router.get('/feed-cadence')
async def feed_cadence(day: date | None=None, start: str | None=Query(None,pattern=r'^\d\d:\d\d$'),
                       end: str | None=Query(None,pattern=r'^\d\d:\d\d$')):
    from app.services.feed_cadence import report
    try:
        return await report(day,start,end)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


@router.get('/market-feed-status')
async def market_feed_status():
    from app.services.market_feed import status
    return await status()


@router.post('/market-feed-retry')
async def market_feed_retry():
    from app.services.market_feed import retry
    return await retry()


@router.get('/screen')
async def screen(day: date | None=None, phase: Literal['pre','live','review']='live',
                 mode: Literal['short','trend']='short',
                 view: Literal['full','summary','table','industry','stock']='full',
                 code: str | None=Query(None, pattern=r'^\d{6}$'),
                 since_rows: str | None=Query(None, pattern=r'^[a-f0-9]{64}$')):
    target = (day or datetime.now(SH).date()).isoformat()
    from app.services import classify
    import asyncio
    if view == 'summary':
        return await service.screen_summary(target, phase)
    if view == 'stock':
        if not code:
            raise HTTPException(422, '个股评分需要证券代码')
        report = await service.build(target, phase, mode, only_code=code)
        rows=await asyncio.to_thread(classify.annotate,report['rows'],target)
        return {'date':target,'row':next(iter(rows),None)}
    report = await service.build(target, phase, mode, include_minute_coverage=True)
    # Presentation only; scoring and paper execution still consume the original rows.
    rows=await asyncio.to_thread(classify.annotate,report['rows'],target)
    if not any(r.get('board_src')!='unclassified' for r in rows):
        if view=='full':
            return report
        rows=report['rows']
    report={**report,'rows':rows,'board_groups':classify.groups(rows),
            'as_of':(report.get('market') or {}).get('as_of') or report.get('quote_time'),
            'src_chain':['wb_evidence','classify']}
    if view == 'full':
        return report
    from app.services.screen_views import screen_response
    return await asyncio.to_thread(screen_response, report, view, since_rows)


@router.get('/market-minute-coverage')
async def market_minute_coverage(day: date | None=None):
    from app.services.market_minute_coverage import latest_coverage
    return await latest_coverage((day or datetime.now(SH).date()).isoformat())


class Collection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    day: date
    stage: Literal['pre','live','review','history','quote','execution','watchquote','intraday']
    codes: list[str]=Field(default_factory=list,max_length=20)

@router.post('/collect')
async def collect(body: Collection):
    if body.day>datetime.now(SH).date():raise HTTPException(422,'不能采集未来日期')
    if body.stage in ('quote','watchquote') and body.day!=datetime.now(SH).date():raise HTTPException(422,'行情只支持当前日期')
    if body.stage in ('history','execution','watchquote','intraday') and (not body.codes or any(len(c)!=6 or not c.isdigit() for c in body.codes)):
        raise HTTPException(422,'请选择1至20只六位股票代码')
    return await service.start_job(body.day.isoformat(),body.stage,list(dict.fromkeys(body.codes)))

@router.get('/jobs/{job_id}')
async def job(job_id:str):
    async with engine.connect() as c:
        row=(await c.execute(text('SELECT * FROM wb_jobs WHERE id=:id'),{'id':job_id})).mappings().first()
    if not row:raise HTTPException(404,'任务不存在')
    return dict(row)

class Plan(BaseModel):
    model_config=ConfigDict(extra='forbid')
    day:date
    code:str=Field(pattern=r'^\d{6}$')
    mode:Literal['short','trend']
    phase:Literal['pre','live','review']
    note:str=Field(default='',max_length=1000)

@router.post('/plans')
async def add_plan(body:Plan):
    from fastapi.encoders import jsonable_encoder
    result=await service.build(body.day.isoformat(),body.phase,body.mode)
    row=next((r for r in result['rows'] if r['code']==body.code),None)
    if not row:raise HTTPException(409,'此日期和阶段暂无该标的证据，请重新加载')
    frozen={'rule_version':service.RULE_VERSION,'row':row,'previous_date':result['previous_date'],'source_collection_time':result['quote_time']}
    async with engine.begin() as c:
        saved=(await c.execute(text('''INSERT INTO wb_plans(trade_date,code,name,mode,phase,note,evidence)
          VALUES(:d,:code,:name,:mode,:phase,:note,CAST(:evidence AS JSONB))
          ON CONFLICT(trade_date,code,mode,phase) DO NOTHING RETURNING id'''),
          {'d':body.day.isoformat(),'code':body.code,'name':row['name'],'mode':body.mode,'phase':body.phase,'note':body.note,
           'evidence':json.dumps(jsonable_encoder(frozen),ensure_ascii=False)})).scalar()
    return {'ok':True,'created':bool(saved),'message':'已冻结观察依据' if saved else '已在观察计划中，原始依据保持不变'}

@router.get('/plans')
async def plans(day: date, view: Literal['full','codes']='full'):
    if view == 'codes':
        async with engine.connect() as c:
            result = await c.execute(text("""
                SELECT code, trade_date, mode, phase FROM wb_plans
                WHERE trade_date=:d
            """), {'d': day.isoformat()})
            return {'items': [dict(r) for r in result.mappings()]}
    async with engine.connect() as c:
        items=(await c.execute(text('SELECT * FROM wb_plans WHERE trade_date<=:d ORDER BY created_at DESC LIMIT 200'),{'d':day.isoformat()})).mappings().all()
    current=await service.build(day.isoformat(),'live','short');prices={r['code']:r for r in current['rows']}
    result=[]
    for p in items:
        item=dict(p);frozen=item['evidence']['row'];now=prices.get(item['code'],{});base=frozen.get('price');price=now.get('price')
        # Same-day historical queries must not evaluate before the frozen source timestamp.
        chronological=now.get('source_at') and frozen.get('source_at') and str(now['source_at'])>=str(frozen['source_at'])
        item.update({'evaluation_date':day.isoformat(),'current_price':price,'reference_price':base,
            'change_since_saved':round((price/base-1)*100,2) if price is not None and base and chronological else None,
            'current_source_at':now.get('source_at')})
        result.append(item)
    return {'items':result,'note':'相对冻结报价的价格变化，不含交易费用，也不代表真实持仓收益。'}

@router.get('/history/{code}')
async def history(code:str,day:date,view:Literal['signal','latest']='signal',refresh:bool=False):
    if len(code)!=6 or not code.isdigit():raise HTTPException(422,'股票代码无效')
    from app.services.history_catalog import history_chart
    from app.services.daily_warehouse import refresh_chart_snapshot
    if refresh:
        from app.services.panel_delivery import schedule
        schedule('history',(code,day,view),lambda:history_chart(code,day.isoformat(),view=view,refresh=refresh_chart_snapshot))
    return await history_chart(code,day.isoformat(),view=view,refresh=None)

@router.get('/preparation')
async def preparation(day:date):
    if day>datetime.now(SH).date():raise HTTPException(422,'不能使用未来盘后数据')
    from app.services.research import preparation as build_preparation
    from app.services import classify
    import asyncio
    result=await build_preparation(day.isoformat())
    if not result.get('rows'):
        return result
    rows=await asyncio.to_thread(classify.annotate,result['rows'],day.isoformat())
    return {**result,'rows':rows,'src_chain':['preparation','classify'],
            'as_of':result.get('as_of') or result.get('generated_at')}

@router.get('/chart-period/{code}')
async def chart_period(code:str,
                       period:Literal['trend','five','5m','1h','4h','day','week','month','year'],
                       day:date | None=None, view:Literal['signal','asof','latest','chart']='latest',
                       adjust:Literal['n','f'] | None=None, history:Literal['current','archive']='current'):
    from fastapi import Response
    from pydantic_core import to_json
    from app.chart_feed.period_cache import CALENDAR, resolve_period
    today = datetime.now(SH).date()
    day = day or today
    if len(code)!=6 or not code.isascii() or not code.isdigit() or day>today:
        raise HTTPException(422,'股票代码或交易日期无效')
    basis = 'f' if period in CALENDAR else 'n'
    if adjust and adjust != basis:
        raise HTTPException(422,'该周期仓库的复权口径为 '+basis)
    view = 'latest' if view == 'chart' else view
    if history == 'archive' and period in CALENDAR:
        from app.chart_feed.local_daily import local_daily
        from app.chart_feed.period_cache import deliver
        now = datetime.now(SH)
        body = await local_daily(code, day.isoformat(), period, view, now, full=True)
        if period == 'day':
            body['forming'] = None
        result = deliver(body, day.isoformat(), now)
    else:
        result = await resolve_period(code, day.isoformat(), period, basis, view=view)
    if period not in CALENDAR:
        from app.chart_feed.store import ParquetStore
        from app.chart_feed.turnover import annotate_review
        result = annotate_review(result,code,ParquetStore().root)
    if period in ('5m', 'trend'):
        # 5分钟轴用 bucket；分时轴用逐点 trend_key。两条公开补洞腿（新浪/柚子）
        # 与重复填充都靠这份本地仓溯源在 tooltip 分腿标注。
        from app.chart_feed.minute_provenance import chart_provenance
        from sqlalchemy.exc import SQLAlchemyError
        try:
            provenance = await chart_provenance(code, day, datetime.now(SH))
        except (SQLAlchemyError, OSError):
            # Preserve local candles if the optional minute evidence DB is offline.
            provenance = {'status':'unavailable','points':[],'holes':[]}
        result = {**result, 'minute_provenance':provenance}
    return Response(to_json(result), media_type='application/json',
                    headers={'X-Data-Gaps': str(result['gaps']['count'])})


@router.get('/chart-warm/{code}')
async def chart_warm(code:str, day:date | None=None,
                     periods:str=Query('5m,1h,4h',max_length=64)):
    """Fire-and-forget local-only cache warm so the next period switch is instant.
    Never queues vendor calls; missing data stays missing until a real repair job."""
    import asyncio
    from app.chart_feed.period_cache import resolve_period, CALENDAR
    today = datetime.now(SH).date()
    day = day or today
    if len(code)!=6 or not code.isascii() or not code.isdigit() or day>today:
        raise HTTPException(422,'股票代码或交易日期无效')
    wanted=[p for p in periods.split(',') if p in {'5m','1h','4h','day','week','month','year'}][:6]
    async def warm(period):
        try:
            await resolve_period(code, day.isoformat(), period, 'f' if period in CALENDAR else 'n',
                                 view='latest', local_only=True, prefetch=True)
        except Exception:
            pass
    for period in wanted:
        asyncio.create_task(warm(period))
    return {'code':code,'day':day.isoformat(),'queued':wanted}


@router.get('/intraday/{code}')
async def intraday(code:str,day:date,refresh:bool=False):
    if len(code)!=6 or not code.isdigit():raise HTTPException(422,'股票代码无效')
    from app.services.intraday_chart import chart_with_observations
    try:
        if refresh:
            from app.services.panel_delivery import schedule
            schedule('intraday',(day,code),lambda:chart_with_observations(code,day.isoformat(),refresh=True))
        return await chart_with_observations(code,day.isoformat(),refresh=False)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc

@router.get('/chart-overlay')
async def chart_overlay(day: date, kind: Literal['index', 'sector'],
                        code: str | None = Query(None, pattern=r'^\d{6}$'),
                        name: str | None = Query(None, min_length=1, max_length=32)):
    """分时对比叠加线：kind=index 用 code，kind=sector 用板块名 name（本地成分聚合）。"""
    if kind == 'index' and not code:
        raise HTTPException(422, '指数叠加需要 code')
    if kind == 'sector' and not name:
        raise HTTPException(422, '板块叠加需要 name')
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能读取未来交易日')
    from app.services import chart_overlay as co
    return await co.overlay(day.isoformat(), kind, code=code, name=name)


@router.get('/index-chart')
async def index_chart(code: str, period: Literal['trend', 'day'] = 'trend', day: date | None = None,
                      limit: int = Query(120, ge=1, le=500), format: Literal['obj','compact']='obj'):
    """指数图表：period=trend 当日分时，period=day 本地日K（只读本地仓库）。"""
    from app.services import index_charts
    from app.services.derived_delivery import encode
    body=await index_charts.chart(code,period,day.isoformat() if day else None,limit,local_only=True)
    return encode(body,'bars',format)


@router.get('/index-strip')
async def index_strip(day: date):
    """今日总览的指数条带（上证/深成/创业板/北证50），独立于行业行情接口。
    服务端 stale-while-revalidate：量脉 idx_realtime 慢时先给上一次快照。"""
    from app.services.index_charts import index_strip_local
    rows = await index_strip_local(day.isoformat())
    return {'day':day.isoformat(),'indices':rows,'count':len(rows),'src_chain':['index_local'],
            'as_of':max((str(r['source_at']) for r in rows if r.get('source_at')),default=None)}


@router.get('/sector-catalog')
async def sector_catalog(kind: Literal['all', 'industry', 'concept'] = 'all', refresh: bool = False):
    """本地板块目录（柚子/同花顺行业 881xxx 与概念 885xxx）：名称↔代码映射。"""
    from app.services import sector_catalog as cat
    data = cat.catalog()
    out = {'day': data.get('day'), 'fetched_at': data.get('fetched_at'), 'source': data.get('source'),
           'as_of':data.get('fetched_at'),'src_chain':['sectors/catalog']}
    if kind in ('all', 'industry'):
        out['industries'] = data.get('industries') or []
    if kind in ('all', 'concept'):
        out['concepts'] = data.get('concepts') or []
    out['count'] = len(out.get('industries') or []) + len(out.get('concepts') or [])
    return out


@router.get('/sector-kline')
async def sector_kline_endpoint(code: str | None = None,
                                name: str | None = Query(None, min_length=1, max_length=32),
                                period: Literal['1', '5', '15', '30', '60', '1d'] = '1',
                                days: int = Query(10, ge=1, le=240), format: Literal['obj','compact']='obj'):
    """板块K线（柚子同花顺板块指数）：code=881xxx/885xxx 或 name=行业/概念名。"""
    from app.services import sector_catalog as cat
    resolved = None
    target = (code or '').strip()
    if not target and name:
        hit = cat.find(name)
        if hit:
            target = hit['code']; resolved = hit
    if not target:
        hint = cat.candidates(name) if name else []
        if hint:
            names = '、'.join(f"{h['name']}（{h['code']}）" for h in hint[:6])
            raise HTTPException(404, f'同花顺板块目录没有「{name}」这个名称（同花顺行业与申万行业不是同一套分类）；相近的有：{names}。请用 code 或在上方选择板块')
        raise HTTPException(404, '本地板块目录没有该名称；可先刷新目录或用代码查询')
    import re
    from app.services import panel_delivery
    from app.services.derived_delivery import encode
    if not re.fullmatch(r'[0-9]{6}(?:\.(?:TI|BK))?',target):
        raise HTTPException(422,'板块代码无效')
    body=await panel_delivery.sector(target,period,days)
    if resolved:
        body = {**body, 'name': resolved['name'], 'kind': resolved['kind'], 'sector_code': resolved['code']}
    return encode(body,'rows',format,('t','open','high','low','close','volume'))


@router.get('/interface-audit')
def interface_audit(progress_only:bool=False):
    from app.services.research import REPORT_DIR, audit_progress, audit_report
    if progress_only:
        return {'active_run':audit_progress(REPORT_DIR,255)}
    return audit_report()

@router.get('/legacy-research')
def legacy_research(day:date):
    from app.services.legacy_research import report
    return report(day.isoformat())

@router.get('/integration-status')
def integration_status(day:date):
    from app.services.integration_status import report
    return report(day.isoformat())

@router.get('/history-study')
async def history_study():
    from app.services.research import history_report
    return history_report()

@router.post('/preparation/plans')
async def freeze_preparation(body:Plan):
    from app.services.research import preparation as build_preparation
    from fastapi.encoders import jsonable_encoder
    if body.phase!='review' or body.day>datetime.now(SH).date():raise HTTPException(422,'只接受已发生日期的盘后备选')
    report=await build_preparation(body.day.isoformat())
    row=next((r for r in report['rows'] if r['code']==body.code),None)
    if row is None:raise HTTPException(409,'当前证据中没有该候选')
    if not report['ready_for_decision']:raise HTTPException(409,'盘后证据尚未齐备或交易日历不足，请先补齐；临时候选不能冻结为正式计划')
    frozen={'rule_version':report['rule_version'],'row':{**row,'source_at':None},'window':report['window'],'sources':report['sources'],
            'reconstruction':body.day!=datetime.now(SH).date(),'execution_status':'未成交，仅观察计划'}
    async with engine.begin() as c:
        saved=(await c.execute(text('''INSERT INTO wb_plans(trade_date,code,name,mode,phase,note,evidence)
            VALUES(:d,:code,:name,:mode,'review',:note,CAST(:evidence AS JSONB))
            ON CONFLICT(trade_date,code,mode,phase) DO NOTHING RETURNING id'''),
            {'d':body.day.isoformat(),'code':body.code,'name':row['name'],'mode':body.mode,'note':body.note,
             'evidence':json.dumps(jsonable_encoder(frozen),ensure_ascii=False)})).scalar()
    return {'created':bool(saved),'message':'备选依据和 T+1 日期已冻结（非成交）' if saved else '已存在，保留原始依据'}

@router.get('/recent-replay')
async def recent_replay():
    from app.services.research import REPORT_DIR
    p=REPORT_DIR/'recent_replay.json'
    return json.loads(p.read_text()) if p.exists() else {'complete':False,'trades':[],'note':'尚未运行近五日回溯'}

@router.get('/readiness')
async def readiness(day:date):
    from app.services.readiness import build
    return await build(day.isoformat())

@router.get('/automation')
async def automation_status():
    from app.services.autocollect import status
    return await status()

@router.post('/automation/tick')
async def automation_tick(request: Request):
    if not request.client or request.client.host not in ('127.0.0.1','::1'):
        raise HTTPException(403,'仅本机定时器可调用')
    from app.services.autocollect import tick
    return await tick()

@router.get("/paper-observer")
async def paper_observer():
    from app.services.paper_observer import report
    return await report()

@router.get('/legacy-portfolio')
def legacy_portfolio():
    from app.services.legacy_portfolio import report
    return report()

@router.get('/archive-segments')
def archive_segments():
    from app.services.research import REPORT_DIR
    p=REPORT_DIR/'archive_segments.json'
    return json.loads(p.read_text()) if p.exists() else {'complete':False,'segments':[],'note':'档案分段验证尚未运行'}

@router.get('/legacy-replay')
def legacy_replay():
    from app.services.research import REPORT_DIR
    p=REPORT_DIR/'legacy_replay.json'
    return json.loads(p.read_text()) if p.exists() else {'complete':False,'trades':[],'note':'旧策略历史研究尚未运行'}

@router.get('/candidate-basis')
async def candidate_basis(target_day:date):
    from app.services.candidate_basis import candidate_basis as basis
    return await basis(target_day.isoformat())


@router.get('/daily-review')
async def daily_review(day:date):
    from app.services.daily_review import report
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能复盘未来交易日')
    return await report(day.isoformat())


@router.get('/holdout-comparison')
async def holdout_comparison(day:date):
    from app.services.holdout_comparison import comparison
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能读取未来实验')
    return await comparison(day.isoformat())


def _research_day(day: date) -> str:
    if day > datetime.now(SH).date():
        raise HTTPException(422, '不能读取未来交易日的研究记录')
    return day.isoformat()


@router.get('/limit-diary/validation')
async def diary_validation(day: date, source: Literal['archive','diary']='archive',
                           mode: Literal['auction','open']='open'):
    from app.services.diary_validation import report
    return await report(_research_day(day),source,mode)


@router.get('/limit-diary')
async def limit_diary(day: date, window: int = 10):
    from app.services.limit_diary import workbench_report
    if window not in (5, 10, 20):
        raise HTTPException(422, '请选择 5、10 或 20 个交易日')
    return await workbench_report(_research_day(day), window)


@router.get('/concept-evidence')
async def concept_evidence(day: date):
    from app.services.sector_evolution import concept_evidence as explain
    return await explain(_research_day(day))


@router.get('/sector-evolution')
async def sector_evolution(day: date, window: int = 10,
                           kind: Literal['industry', 'concept', 'auction', 'concept_ths', 'concept_prior'] = 'industry',
                           key: str | None = Query(None, min_length=1, max_length=96)):
    from app.services.sector_evolution import report
    if window not in (5, 10, 20):
        raise HTTPException(422, '请选择 5、10 或 20 个交易日')
    return await report(_research_day(day), window=window, kind=kind, key=key)


@router.get('/terminal-evidence/{code}')
async def terminal_evidence(code: str, day: date):
    from app.services.terminal_evidence import report
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise HTTPException(422, '股票代码须为六位数字')
    return await report(code, _research_day(day))


@router.get('/trade-attribution')
async def trade_attribution(day: date):
    from app.services.trade_attribution import report
    return await report(_research_day(day))


@router.get('/experiment-lab')
async def experiment_lab(day: date):
    from app.services.experiment_lab import report
    return await report(_research_day(day))


@router.get('/execution-desk')
async def execution_desk(day:date):
    from app.services.execution_desk import report
    return await report(day.isoformat())

@router.get('/primary-replay')
def primary_replay():
    from app.services.research import REPORT_DIR
    p=REPORT_DIR/'primary_replay.json'
    return json.loads(p.read_text()) if p.exists() else {'complete':False,'trades':[],'note':'主策略历史重建尚未完成'}

@router.get('/market-mood')
async def market_mood(day:date):
    from app.services.market_mood import report
    body=await report(day.isoformat())
    return {**body,'src_chain':['wb_evidence','breadth']}

class DataQuery(BaseModel):
    model_config=ConfigDict(extra='forbid')
    api:str=Field(pattern=r'^[a-z0-9_]{1,80}$')
    params:dict[str,str|int|float|bool]=Field(default_factory=dict)
    refresh:bool=False
    symbol:str|None=Field(default=None,pattern=r'^[0-9]{6}$')
    context_day:date|None=None

@router.get('/data-catalog')
async def data_catalog():
    import asyncio
    from app.services.data_browser import active_catalog
    from app.datahub.inventory import inventory
    directory = await active_catalog()
    datasets = await asyncio.to_thread(inventory.read)
    # One consolidated surface: purchased vendor receipts plus every local warehouse.
    return {**directory, 'local_datasets': datasets}

@router.get('/data-sample/{api}')
async def data_sample(api:str):
    import asyncio
    from app.services.audit_samples import read
    from app.liangmai.contracts import ENDPOINTS
    if api not in ENDPOINTS:raise HTTPException(404,'未知行情接口')
    return await asyncio.to_thread(read,api) or {'api':api,'status':'missing','sample':True,'rows':[],'total_rows':0,
                                                 'reason':'尚无此接口已落盘的成功实测样本'}

@router.post('/data-query')
async def data_query(body:DataQuery):
    from app.services.data_browser import query
    day=body.context_day.isoformat() if body.context_day else None
    try:
        if body.refresh:
            from app.services.panel_delivery import deliver
            return await deliver('data-query',[body.api,body.params,body.symbol,day],
                lambda:query(body.api,body.params,True,body.symbol,day),wait=True,ttl=60)
        return await query(body.api,body.params,False,body.symbol,day)
    except (ValueError,TypeError) as exc:raise HTTPException(422,str(exc))

@router.get('/strategy-evidence')
async def strategy_evidence():
    from app.services.strategy_evidence import report
    return await report()


@router.get('/exit-study')
def exit_study():
    from app.services.exit_study import report
    return report()

class DailyBackfill(BaseModel):
    model_config=ConfigDict(extra='forbid')
    start:date
    end:date
    codes:list[str]=Field(min_length=1,max_length=20)
    retry:bool=False

@router.get('/daily-backfill')
async def daily_backfill_status(start:date,end:date):
    import asyncio
    from app.services.daily_warehouse import universe,status
    try:
        meta=await universe(start.isoformat(),end.isoformat())
        return {**meta,**await asyncio.to_thread(status,start.isoformat(),end.isoformat())}
    except ValueError as exc:raise HTTPException(422,str(exc))

@router.post('/daily-backfill')
async def daily_backfill(body:DailyBackfill):
    from app.services.daily_warehouse import collect_batch
    try:return await collect_batch(body.start.isoformat(),body.end.isoformat(),body.codes,body.retry)
    except ValueError as exc:raise HTTPException(422,str(exc))


@router.get('/qfq-history-status')
def qfq_history_status():
    from app.services.daily_warehouse import ROOT
    root=ROOT/'history_repair'
    result={'status':'pending','reason':'等待首次日线库存核对'}
    if (root/'qfq-coverage.json').is_file():
        result=json.loads((root/'qfq-coverage.json').read_bytes())
    if (root/'qfq-worker.json').is_file():
        result['worker']=json.loads((root/'qfq-worker.json').read_bytes())
    return result


@router.get('/daily-backfill-progress')
def daily_backfill_progress():
    from app.services.research import REPORT_DIR
    files=list(REPORT_DIR.glob('market_daily_????-??-??_????-??-??.json'))
    if not files:return {'state':'idle'}
    p=max(files,key=lambda p:p.stat().st_mtime)
    report=json.loads(p.read_text())
    report['unresolved']=[r for r in report.pop('items',[]) if r['status'] not in ('complete','not_applicable')][:50]
    return report

@router.get('/storage-management')
async def storage_management():
    from app.services.storage_management import report
    return await report()

@router.get('/history-coverage/{code}')
async def history_coverage(code:str,start:date,end:date):
    import asyncio
    from app.config import get_settings
    from app.services.market_session import stored_calendar
    from app.services.history_index import coverage
    if len(code)!=6 or not code.isdigit() or start>end:raise HTTPException(422,'代码或日期范围无效')
    sessions=await stored_calendar()
    if not sessions or start.isoformat()<min(sessions)[:4]+'-01-01' or end.isoformat()>max(sessions):raise HTTPException(422,'该范围缺少完整交易日历，不能宣称缺口已核验')
    settings=get_settings();paths=list(dict.fromkeys(p for p in [settings.legacy_market_db,*settings.legacy_history_archives.split('|')] if p))
    return await asyncio.to_thread(coverage,code,start.isoformat(),end.isoformat(),sessions,paths)


@router.get('/sample-iteration')
def sample_iteration():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'sample_iteration.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    return {'ready':True,**{k:v for k,v in report.items() if k not in ('trades','codes')}}


@router.get('/limit-lhb-iteration')
def limit_lhb_iteration():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'limit_lhb_iteration.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    return {'ready':True,**{k:v for k,v in report.items() if k not in ('trades','codes')}}


@router.get('/context-timeline-replay')
def context_timeline_replay():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'context_timeline_replay.json'
    if not path.exists():return {'ready':False}
    return {'ready':True,**json.loads(path.read_text())}


@router.get('/context-hold-study')
def context_hold_study():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'context_hold_study.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    broad=REPORT_DIR/'limit_lhb_hold_study.json'
    if broad.exists():
        data=json.loads(broad.read_text())
        report['historical']={k:data[k] for k in ('version','coverage','common_cohorts','limitations','rows')}
    return {'ready':True,**report}


@router.get('/auction-coverage-audit')
def auction_coverage_audit():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'auction_coverage_audit.json'
    return {'ready':True,**json.loads(path.read_text())} if path.exists() else {'ready':False}


@router.get('/morning-setup-audit')
def morning_setup_audit():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'morning_setup_audit.json'
    return {'ready':True,**json.loads(path.read_text())} if path.exists() else {'ready':False}


@router.get('/entry-filter-audit')
def entry_filter_audit():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'entry_filter_audit.json'
    return {'ready':True,**json.loads(path.read_text())} if path.exists() else {'ready':False}


@router.get('/expanded-strategy-sample')
def expanded_strategy_sample():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'expanded_strategy_sample.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    return {'ready':True,**{k:v for k,v in report.items() if k not in ('daily_trades','minute_trades','sources','minute_archives')}}


@router.get('/strategy-walkforward')
def strategy_walkforward():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'strategy_walkforward.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    # Keep per-trial training ledgers local; show the preselected candidate and its later test.
    report['folds']=[{k:v for k,v in f.items() if k not in ('training','comparison')} for f in report['folds']]
    return {'ready':True,**report}


@router.get('/hot-sector-exits')
def hot_sector_exits():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'hot_sector_exits.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    samples=report.pop('samples',[])
    # Latest mature examples, selected by date/code rather than returns.
    report['examples']=sorted([s for s in samples if all(p['status']=='reference' for p in s['paths'].values())],key=lambda s:(s['day'],s['code']),reverse=True)[:6]
    return {'ready':True,**report}


@router.get('/five-day-exits')
def five_day_exits():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'five_day_exits.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    samples=report.pop('samples',[])
    report['examples']=sorted([s for s in samples if s['window_status']=='complete'],key=lambda s:(s['day'],s['code']),reverse=True)[:6]
    return {'ready':True,**report}


@router.get('/evolved-research')
def evolved_research():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'evolved_research.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    selected=report.pop('selected',{})
    report['examples']=sorted(selected.get('complete',[]),key=lambda r:(r['day'],r['code']),reverse=True)[:8]
    return {'ready':True,**report}


@router.get('/evolved-v2')
def evolved_v2():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'evolved_v2.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    report.pop('selected',None)
    return {'ready':True,**report}


@router.get('/market-confirm-v3')
def market_confirm_v3():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'market_confirm_v3.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text());report.pop('selected',None)
    return {'ready':True,**report}


@router.get('/portfolio-v4')
def portfolio_v4():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'portfolio_v4.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    for segment in report['splits']:
        for row in segment['rows']:
            for mode in ('normal','stress'):
                row[mode].pop('trades',None)
                row[mode].pop('curve',None)
    return {'ready':True,**report}


@router.get('/short-monthly-v5')
def short_monthly_v5():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'short_monthly_v5.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    for row in report['rows']:
        for mode in ('normal','stress','train'):
            row[mode].pop('trades',None)
            row[mode].pop('curve',None)
    return {'ready':True,**report}


@router.get('/blogger-review')
def blogger_review(day:date|None=None):
    from app.services.blogger_review import report
    return report(day or datetime.now(SH).date())


@router.get('/strategy-brief')
def strategy_brief():
    from app.services.strategy_brief import build
    return build()


@router.get('/extended-holds-v6')
def extended_holds_v6():
    from app.services.research import REPORT_DIR
    path=REPORT_DIR/'extended_holds_v6.json'
    if not path.exists():return {'ready':False}
    report=json.loads(path.read_text())
    for row in report['rows']:
        for segment in row['segments']:
            for mode in ('normal','stress'):
                segment[mode].pop('trades',None)
                segment[mode].pop('curve',None)
    return {'ready':True,**report}


@router.get('/execution-ledger')
async def execution_ledger():
    from app.services.execution_ledger import report
    return await report()

@router.get('/session-watch')
def session_watch():
    from app.services.session_watch import latest
    return latest()


@router.get('/simulation-account')
async def simulation_account(day:date|None=None, compact:bool=False, active:bool=False):
    from app.services.paper_account import report
    return await report(day.isoformat() if day else None, compact=compact, active=active)


@router.get('/leader-first-yin')
async def leader_first_yin(day:date):
    """Local prior closes, as seen by the end of the selected market date."""
    from app.database import engine
    from app.services.market_session import stored_calendar
    from app.shadow.leader_receipts import study
    if day>datetime.now(SH).date():
        raise HTTPException(422,'不能查看未来收盘证据')
    target=day.isoformat()
    days=sorted({d for d in await stored_calendar() if d<=target})
    if not days or days[-1]!=target:
        return dict(day=target,status='missing',reason='所选日期非已确认交易日',
                    items=[],excluded_high=[],missing_days=[target])
    async with engine.connect() as c:
        return await study(c,days)


@router.get('/shadow-account')
def shadow_account(day:date|None=None):
    """Paper only. A GET never starts a trial or calls a quote provider."""
    from sqlite3 import Error
    from app.shadow import runner, store
    if day and day>datetime.now(SH).date():
        raise HTTPException(422,'不能查询未来账户')
    try:
        return dict(store.summary(day.isoformat() if day else None), running=runner.running())
    except (Error, OSError, ValueError, RuntimeError):
        raise HTTPException(503, '独立试验账户存档待核对')


@router.get('/research-factor')
def research_factor(day:date):
    from app.services.experimental_factor import snapshot
    return snapshot(day.isoformat())


@router.get('/tick-pulse')
async def tick_pulse(day:date, asof:datetime):
    from app.services.quote_calibrate import latest_pulses
    if asof.tzinfo is None:
        raise HTTPException(422,'观察时点必须包含时区')
    try:
        return await latest_pulses(day,asof)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


async def _archive(request, day, kind):
    import asyncio
    from app.services import derived_delivery as delivery
    today=datetime.now(SH).date()
    if day>today:
        raise HTTPException(422,'不能读取未来日期')
    body=await asyncio.to_thread(delivery.read_doc,kind,day.isoformat())
    return delivery.response(request,body,immutable=day<today)


@router.get('/snapshot/{day}')
async def snapshot_archive(request:Request,day:date):
    return await _archive(request,day,'market_snapshot')


@router.get('/breadth/{day}')
async def breadth_archive(request:Request,day:date):
    return await _archive(request,day,'breadth')


@router.get('/classify/{day}')
async def industry_archive(request:Request,day:date):
    return await _archive(request,day,'classify')


@router.get('/kline/{code}')
async def local_kline(request:Request,code:str,day:date,
                       period:Literal['5m','15m','30m','60m','1d'],
                       format:Literal['compact','obj']='compact',sessions:int=Query(1,ge=1,le=10),
                       terminal:bool=False,view:Literal['latest','asof','signal']='latest'):
    from app.services import derived_delivery as delivery
    today=datetime.now(SH).date()
    if len(code)!=6 or not code.isascii() or not code.isdigit() or day>today:
        raise HTTPException(422,'无效股票代码或日期')
    body=(await delivery.terminal(code,day.isoformat(),period,view,sessions) if terminal
          else await delivery.kline(code,day.isoformat(),period,sessions))
    if period != '1d':
        from app.chart_feed.store import ParquetStore
        from app.chart_feed.turnover import annotate_review
        body = annotate_review(body,code,ParquetStore().root)
    return delivery.response(request,delivery.encode(body,fmt=format),
                             immutable=day<today and not body.get('unverified_days'))
