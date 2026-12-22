"""Session boundaries, replay identity, hot chart corrections and local-only SSE."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from app.routers import chart_feed
from app.services.data_evidence import SH
from app.services.session_hot import SessionHot, market_rows

DAY='2026-12-18'
CODE='603191'
AT=datetime(2026,12,18,14,0,tzinfo=SH)


def snap(v,n=20):
    return dict(code=CODE,date=DAY,frequency='1m',version=str(v),quality={},collection={},
                rows=[dict(time=f'{DAY} 09:{i:02d}:00',open=10,close=11,low=9,high=12,
                           volume_lots=2,amount_yuan=2000,source='local',code=CODE)
                      for i in range(31,31+n)])


def test_rebuild_only_changed_buckets_and_never_aggregate_sampled_close():
    hot=SessionHot(lambda: AT)
    with hot.subscribe(DAY,CODE) as topic:
        topic.replace(snap('a'))
        before=hot.bars(DAY,CODE,'5m')
        assert len(before)==4 and before[0]['volume_lots']==10
        assert hot.bars(DAY,CODE,'15m')[0]['complete']
        b=snap('b')
        b['rows'][1].update(price_kind='sampled_quote',volume_lots=9000)
        topic.replace(b)
        now=hot.bars(DAY,CODE,'5m')
        assert now[1] is before[1] and now[0] is not before[0]
        assert now[0]['volume_lots']==8 and now[0]['partial']
        assert hot.bars(DAY,CODE,'15m')[0]['partial']
        topic.replace(snap('c',5))
        assert len(hot.bars(DAY,CODE,'5m'))==1
        assert len(topic.since('a')[1][1]['removed'])==15
    assert hot.bars(DAY,CODE,'5m') is None


def test_clock_and_capacity_do_not_leak_prior_day_or_after_close():
    clock=[AT]
    hot=SessionHot(lambda:clock[0],capacity=1)
    with hot.subscribe('2026-12-17',CODE) as old:
        assert old is None
    with hot.subscribe(DAY,CODE) as t,hot.subscribe(DAY,'600198') as extra:
        assert extra is None
        t.replace(snap('a'))
        wake=t.wake
        hot.invalidate(DAY,[CODE+'.SH'])
        assert wake.is_set()
        hot.publish(DAY,{CODE:dict(price=15)},'local')
        hot.publish(DAY,{},'error')
        assert hot.market[CODE]['price']==15
        clock[0]=AT.replace(hour=15)
        assert hot.bars(DAY,CODE,'1m') is None and not hot.market
        assert not hot.stats()['clients']


def test_quote_projection_filters_future_and_wrong_day():
    q=dict(dm=CODE,p=11,pc=10,t=AT.isoformat())
    out=market_rows([q,dict(q,t='2026-12-17 14:10:00'),dict(q,p=12,t=DAY+' 14:10:00')],AT)
    assert out=={CODE:dict(code=CODE,price=11,pct=10,source_at=AT.isoformat())}


async def test_replay_last_event_id_without_baseline_and_expired_cursor(monkeypatch):
    hot=SessionHot(lambda:AT)
    monkeypatch.setattr(chart_feed,'hot',hot)
    monkeypatch.setattr(chart_feed,'stored_calendar',AsyncMock(return_value=[DAY]))
    monkeypatch.setattr(chart_feed,'selected_day',lambda d:DAY)
    reader=AsyncMock(return_value=snap('20',20))
    monkeypatch.setattr(chart_feed,'snapshots',SimpleNamespace(entries={},read=reader))
    with hot.subscribe(DAY,CODE) as t:
        for i in range(1,21):
            t.replace(snap(i,i))
        assert t.since('1')[0][0]=='snapshot'
    request=SimpleNamespace(headers={'last-event-id':'18'},is_disconnected=AsyncMock(return_value=False))
    reply=await chart_feed.live_stream(request,code=CODE,date=AT.date(),since='1')
    events=reply.body_iterator
    try:
        assert 'connected' in await anext(events)
        assert 'id: 19\nevent: bars' in await anext(events)
        assert 'id: 20\nevent: bars' in await anext(events)
    finally:
        await events.aclose()
    assert hot.stats()['clients']==0


async def test_market_event_is_shared_and_invalidated(monkeypatch):
    hot=SessionHot(lambda:AT)
    monkeypatch.setattr(chart_feed,'hot',hot)
    monkeypatch.setattr(chart_feed,'stored_calendar',AsyncMock(return_value=[DAY]))
    reader=AsyncMock(return_value=dict(phase='live',as_of=AT.isoformat()))
    monkeypatch.setattr(chart_feed,'_feed_status',reader)
    request=SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    feeds=[chart_feed._events(request,DAY,None,'') for _ in range(2)]
    try:
        await asyncio.gather(*(anext(f) for f in feeds))
        results=await asyncio.gather(*(anext(f) for f in feeds))
        assert results[0]==results[1] and 'event: market' in results[0]
        reader.assert_awaited_once()
        reader.return_value=dict(phase='stale',as_of=AT.isoformat(),error_code='502')
        hot.publish(DAY,{},'market_snapshot_all')
        assert '502' in await asyncio.wait_for(anext(feeds[0]),.5)
    finally:
        for f in feeds:
            await f.aclose()


async def test_real_mount_closed_stream_only_reports_closed(monkeypatch):
    app=FastAPI()
    app.include_router(chart_feed.router)
    monkeypatch.setattr(chart_feed,'stored_calendar',AsyncMock(return_value=[]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as client:
        resp=await client.get('/api/live/stream')
        assert resp.status_code==200 and 'event: closed' in resp.text
        assert resp.headers['content-type'].startswith('text/event-stream')
        assert (await client.get('/api/live/stream?code=abc')).status_code==422
        assert (await client.get('/api/live/stream?date=2999-01-01')).status_code==422


async def test_cold_read_non_subscriber_local_only_no_hot_pollution(monkeypatch):
    from app.services import session_hot
    hot=SessionHot(lambda:AT)
    monkeypatch.setattr(session_hot,'hot',hot)
    full=snap('v')
    full['rows']=[dict(full['rows'][0],time=f'{DAY} {hour:02}:{mm:02}:00')
                  for hour,mm in (divmod(m,60) for m in range(571,691))]
    read=AsyncMock(return_value=full)
    assert not await session_hot.local_bars('2026-12-17',CODE,'5m',reader=read)
    read.assert_not_called()
    for width in (5,15,30,60):
        rows=await session_hot.local_bars(DAY,CODE,f'{width}m',reader=read)
        assert len(rows)==120//width and all(r['complete'] for r in rows)
        assert rows[-1]['time']==DAY+' 11:30:00'
    assert not hot.topics
