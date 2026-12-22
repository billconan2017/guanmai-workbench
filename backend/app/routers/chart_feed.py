"""Local chart delivery. Only the explicit POST registers collection interest."""
import asyncio
import json
import logging
import time
from datetime import date,datetime
from typing import Annotated

from fastapi import APIRouter,HTTPException,Query,Request
from fastapi.responses import StreamingResponse

from app.chart_feed import collector
from app.chart_feed.market_minutes import read_market_minutes
from app.chart_feed.reader import LocalSnapshots,digest,sse_packet,stream_event
from app.chart_feed.store import ParquetStore
from app.services.data_evidence import SH
from app.services.session_hot import hot
from app.services.market_session import stored_calendar

router=APIRouter(tags=['本地分时'])
Symbol=Annotated[str,Query(pattern=r'^[0-9]{6}$')]
snapshots=LocalSnapshots(ParquetStore(),collector.snapshot_status,market_reader=read_market_minutes)


def selected_day(value):
    if value>datetime.now(SH).date():
        raise HTTPException(422,'不能读取未来行情')
    return value.isoformat()


@router.get('/intraday')
async def intraday(code:Symbol,date:date):
    """Read normalized local bars, with a content version and their real source time."""
    return await snapshots.read(code,selected_day(date))


@router.post('/api/workbench/chart-watch')
async def watch(code:Symbol,date:date):
    day=selected_day(date)
    result=await collector.watch(code,day)
    if result['status']=='queued':
        collector.warm_watch(code,day)
    return result


@router.get('/api/workbench/chart-feed-status')
async def feed_status():
    from app.chart_feed.period_cache import cache_status
    from app.datahub.inventory import inventory
    status = await collector.feed_status()
    return {**status,'period_cache':await asyncio.to_thread(cache_status),'datasets':await asyncio.to_thread(inventory.read),
            'session_hot':hot.stats()}


@router.get('/api/workbench/gateway-opening-budget')
async def opening_budget(day:date):
    from app.liangmai.client import liangmai
    return await asyncio.to_thread(liangmai._attempt_budget.opening, selected_day(day))


@router.get('/stream')
async def stream(request:Request,code:Symbol,date:date,since:str=Query('',max_length=64)):
    day=selected_day(date)
    cursor=request.headers.get('last-event-id',since)

    async def events():
        previous=snapshots.previous(code,day,cursor)
        yield 'retry: 3000\n: connected\n\n'
        heartbeat=time.monotonic()
        while not await request.is_disconnected():
            current=await snapshots.read(code,day)
            if previous is not None or cursor!=current['version']:
                event=stream_event(previous,current)
                if event:
                    yield sse_packet(*event)
                    heartbeat=time.monotonic()
            previous=current
            if time.monotonic()-heartbeat>=15:
                yield ': heartbeat\n\n'
                heartbeat=time.monotonic()
            await asyncio.sleep(2)

    return StreamingResponse(events(),media_type='text/event-stream',
                             headers={'Cache-Control':'no-cache, no-transform','X-Accel-Buffering':'no'})


def _notice(event, data):
    # No id on advisory notices: the browser retains its last applied bar id.
    return f'event: {event}\ndata: {json.dumps(data,ensure_ascii=False,allow_nan=False)}\n\n'


async def _feed_status():
    from app.services.market_feed import status
    state=await status()
    return dict(state,src_chain=[hot.source or 'wb_market_minute'],snapshot_codes=len(hot.market))


async def _events(request,day,code,cursor):
    yield 'retry: 3000\n: connected\n\n'
    try:
        active=hot.valid(day) and day in await stored_calendar()
    except Exception:
        active=False
    if not active:
        yield _notice('closed',dict(day=day,status='closed',reason='非当日交易时段或日历待核'))
        return
    heartbeat=time.monotonic()
    last_quote=None
    with hot.subscribe(day,code) as topic:
        if topic is None:
            yield _notice('deferred',dict(day=day,reason='订阅已满，使用本地快照'))
            return
        while not await request.is_disconnected():
            now=hot.clock()
            hm=now.strftime('%H:%M')
            if not hot.valid(day) or not ('09:30'<=hm<'11:30' or '13:00'<=hm<'15:00'):
                yield _notice('closed',dict(day=day,status='closed'))
                return
            wake=topic.wake
            try:
                if code:
                    quote=hot.market.get(code)
                    if quote and quote!=last_quote:
                        yield _notice('quote',dict(quote,day=day,as_of=quote['source_at'],
                                                   src_chain=[hot.source]))
                        last_quote=quote
                    async def read():
                        # A collector commit may arrive inside the existing
                        # one-second local cache TTL. Recheck on notification.
                        entry=snapshots.entries.get((code,day))
                        if entry:
                            entry.checked=0
                        return await snapshots.read(code,day)
                    async with asyncio.timeout(6):
                        await topic.refresh(read,5)
                    for kind,payload in topic.since(cursor):
                        cursor=payload['version']
                        quality=payload.get('quality') or {}
                        at=(payload.get('collection') or {}).get('source_time') or quality.get('as_of')
                        yield sse_packet(kind,dict(payload,as_of=at,src_chain=quality.get('sources') or ['chart_bars']))
                else:
                    async with asyncio.timeout(6),topic.lock:
                        if time.monotonic()-topic.checked>=10:
                            topic.checked=time.monotonic()
                            state=await _feed_status()
                            topic.present=dict(state,version=digest(state))
                    state=topic.present
                    if state and state['version']!=cursor:
                        cursor=state['version']
                        yield sse_packet('market',state)
            except Exception as exc:
                logging.getLogger(__name__).warning('行情推送暂缺 (%s)',type(exc).__name__)
                yield _notice('deferred',dict(day=day,reason='本地行情暂不可读，正在重连'))
                return
            left=15-(time.monotonic()-heartbeat)
            if left<=0:
                yield ': heartbeat\n\n'
                heartbeat=time.monotonic()
                left=15
            try:
                await asyncio.wait_for(wake.wait(),min(left,5 if code else 10))
            except asyncio.TimeoutError:
                pass


@router.get('/api/live/stream')
async def live_stream(request:Request,code:Symbol|None=None,date:date|None=None,
                      since:str=Query('',max_length=64)):
    """Local SSE. Omit code for shared market state, supply it for quote and OHLC deltas."""
    day=selected_day(date or datetime.now(SH).date())
    cursor=request.headers.get('last-event-id') or since
    return StreamingResponse(_events(request,day,code,cursor),media_type='text/event-stream',
                             headers={'Cache-Control':'no-cache, no-transform','X-Accel-Buffering':'no'})
