"""Clocked, offline grants on a disposable meter, including the 09:32 outage."""
import asyncio
from collections import Counter
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from multiprocessing import get_context

import httpx
import pytest

from app.chart_feed import panel_windows as windows
from app.config import Settings
from app.liangmai import attempt_budget as limits
from app.liangmai.bucket import GatewaySlots, foreground_chart
from app.liangmai.client import LiangmaiClient


START = datetime(2026, 12, 14, 9, 30, tzinfo=limits.SH)


def grant(meter, context, api):
    token=context.set(True)
    try:
        return meter.start(api,'standard')
    finally:
        context.reset(token)


@pytest.mark.parametrize('outage',[False,True])
def test_busy_open_keeps_panel_and_watch_turns_across_clients(tmp_path,monkeypatch,outage):
    from app.liangmai.client import liangmai
    from app.services.market_panels import panel_sources
    clock=START
    main,other=[limits.AttemptBudget(tmp_path/'meter',lambda:clock) for _ in range(2)]
    monkeypatch.setattr(liangmai,'_attempt_budget',main)
    panels=Counter()
    for i in range(30):
        clock=START+timedelta(minutes=i)
        for _ in range(3):
            assert other.start('kline_vip_history','calibration') is None
            assert other.start('kline_history','standard') is None
            assert grant(other,foreground_chart,'market_quote_multi') is None
        for name,second in [('mood-snapshot',1),('capital-flow',4),('intraday-monitor',7)]:
            clock=clock.replace(second=second)
            plan=windows.choose_opening(name,clock,{},{},windows.opening_budget(clock))
            assert plan==set(panel_sources(name,True))
            for api in plan:
                assert grant(main,limits.intraday_panel,api) is None
                panels[name]+=1
        clock=clock.replace(second=11)
        assert grant(main,limits.watched_chart,'kline_vip_history') is None
        clock=clock.replace(second=20)
        if not outage or i<2:
            assert main.start('market_snapshot_all','standard') is None
            assert other.start('market_snapshot_all','standard')
        assert other.start('market_quote_all','standard') is None
    clock=START+timedelta(minutes=30)
    snap=other.opening('2026-12-14')
    counts=Counter()
    for r in snap['by_minute']:
        counts[r['kind']]+=r['calls']
    assert snap['limit']==5400 and snap['minute_limit']==180
    assert snap['observed_attempts']==30*(9+17+1+1)+(2 if outage else 30)
    assert sum(r['calls'] for r in snap['by_minute']
               if r['api']=='market_snapshot_all')==(2 if outage else 30)
    assert sum(r['calls'] for r in snap['by_minute'] if r['api']=='market_quote_all')==30
    assert counts['watched_chart']==30 and counts['intraday_panel']==510
    assert panels=={'mood-snapshot':150,'capital-flow':180,'intraday-monitor':180}
    assert main.start('kline_history','standard') is None


@pytest.mark.parametrize('hour,minute',[(9,30),(10,0),(13,0)])
def test_each_session_has_180_host_starts_and_four_reserves(tmp_path,hour,minute):
    now=START.replace(hour=hour,minute=minute)
    main,other=[limits.AttemptBudget(tmp_path/'meter',lambda:now) for _ in range(2)]
    for _ in range(120):
        assert other.start('basic_trade_calendar','standard') is None
    assert main.start('basic_trade_calendar','standard')==('background_minute',60)
    for _ in range(56):
        assert grant(other,foreground_chart,'market_quote_multi') is None
    assert grant(other,foreground_chart,'market_quote_multi')==('gateway_minute',60)
    assert other.start('market_quote_all','standard')==('gateway_minute',60)
    assert main.capacity(now)['panel_available']==1
    assert grant(main,limits.intraday_panel,'flow_sector_map') is None
    assert grant(other,limits.intraday_panel,'stockpool_strong')==('gateway_minute',60)
    assert grant(main,limits.watched_chart,'kline_vip_history') is None
    assert other.start('kline_vip_history','calibration') is None
    assert main.start('market_snapshot_all','standard') is None
    assert other.capacity(now)['total_used']==180
    assert other.start('market_quote_all','standard')==('gateway_minute',60)
    now+=timedelta(minutes=1)
    assert other.capacity(now)['total_used']==0
    assert grant(other,limits.watched_chart,'kline_vip_history') is None
    assert grant(main,limits.intraday_panel,'flow_sector_map') is None
    assert main.start('market_snapshot_all','standard') is None


def occupy_shared(root, ready, stop):
    async def run():
        gate = GatewaySlots(root)
        async with AsyncExitStack() as held:
            for _ in range(3):
                await held.enter_async_context(gate.take(True, lane='shared'))
            ready.set()
            await asyncio.to_thread(stop.wait, 8)
    asyncio.run(run())


async def test_three_dedicated_wires_survive_cross_process_load(tmp_path):
    ctx = get_context('spawn')
    ready, stop = ctx.Event(), ctx.Event()
    child = ctx.Process(target=occupy_shared, args=(tmp_path, ready, stop))
    child.start()
    try:
        assert await asyncio.to_thread(ready.wait, 5)
        gate = GatewaySlots(tmp_path)
        async with asyncio.timeout(2), AsyncExitStack() as held:
            for lane in ['shared','watched_chart','intraday_panel','snapshot']:
                if lane != 'shared':
                    await held.enter_async_context(gate.take(True, lane=lane))
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(.08), gate.take(True, lane=lane):
                        pytest.fail('another protected wire was borrowed')
    finally:
        stop.set()
        await asyncio.to_thread(child.join, 5)
    assert child.exitcode == 0


MINUTE = dict(full_code='600198.SH', interval='1', cq='n', lt=1,
              st='20261214093000', et='20261214093100')


async def minute(client, visible, mark=None, **changes):
    token = limits.watched_chart.set(visible)
    try:
        return await client.chart_request('kline_vip_history', dict(MINUTE, **changes),
                                          timeout=10, on_attempt=mark,
                                          priority='calibration' if visible is None else 'standard')
    finally:
        limits.watched_chart.reset(token)


@pytest.mark.parametrize('hour', [10, 13])
async def test_watch_joining_queued_calibration_can_progress_after_open(monkeypatch, hour):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return START.replace(hour=hour).astimezone(tz)
    monkeypatch.setattr('app.liangmai.client.datetime',Clock)
    client = LiangmaiClient(Settings(_env_file=None,liangmai_token='test'))
    sent = []
    async def record(api, *args, **kw):
        sent.append((api, kw['priority']))
        return dict(ok=True,_meta={'remoteCalls':1})
    monkeypatch.setattr(client,'_send_permitted',record)
    async with asyncio.timeout(2), AsyncExitStack() as held:
        for _ in range(3):
            await held.enter_async_context(client._wire_slots.take(True,lane='shared'))
        # Saturate the two independent calibration permits as well, so that
        # this exercises a queued coalesced request, even on the new lanes.
        for _ in range(2):
            await held.enter_async_context(client._wire_slots.take(True,lane='calibration'))
        owner = asyncio.create_task(minute(client,None))
        await asyncio.sleep(.06)
        assert not sent
        assert (await minute(client,True))['_meta']['remoteCalls']==0
        assert (await owner)['_meta']['remoteCalls']==1
        token = limits.intraday_panel.set(True)
        try:
            await client._send('stockpool_limit_up',{})
        finally:
            limits.intraday_panel.reset(token)
        await client._send('market_snapshot_all',{})
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client._send('market_quote_multi',{}),.08)
        assert sent==[('kline_vip_history','calibration'),('stockpool_limit_up','standard'),
                      ('market_snapshot_all','standard')]


@pytest.mark.parametrize('first,second',[(True,None),(None,True),(False,None)])
async def test_watch_and_calibration_share_only_one_physical_minute_attempt(first,second):
    client = LiangmaiClient(Settings(_env_file=None,liangmai_token='test'))
    client._attempt_budget = limits.AttemptBudget(None,lambda:START.replace(hour=10))
    started, release = asyncio.Event(), asyncio.Event()
    callbacks = []
    async def respond(req):
        started.set()
        await release.wait()
        return httpx.Response(200,json={'code':0,'data':[{'t':1}]})
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        async with asyncio.timeout(3):
            owner = asyncio.create_task(minute(client, first, lambda:callbacks.append('owner')))
            await started.wait()
            other = asyncio.create_task(minute(client, second, lambda:callbacks.append('joiner'), interval=1))
            await asyncio.sleep(0)
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
            release.set()
            result = await other
            assert result['ok'] and result['_meta']['coalesced'] and result['_meta']['remoteCalls']==0
            assert callbacks == ['owner'] and not client._minute_waiters
            assert client.get_status()['remoteCalls']==1
    finally:
        await client.close()


async def test_joined_visible_minute_keeps_calibration_meter_and_chart_reserve():
    client = LiangmaiClient(Settings(_env_file=None,liangmai_token='test'))
    meter = client._attempt_budget = limits.AttemptBudget(None,lambda:START)
    for _ in range(176):
        assert grant(meter,foreground_chart,'market_quote_multi') is None
    assert grant(meter,foreground_chart,'market_quote_multi')
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200,json={'code':0,'data':[{'t':1}]})))
    try:
        owner, viewer = await asyncio.gather(minute(client,None),minute(client,True))
        assert owner['ok'] and owner['_meta']['remoteCalls']==1
        assert viewer['ok'] and viewer['_meta']['remoteCalls']==0
        assert grant(meter,limits.watched_chart,'kline_vip_history') is None
        assert meter.start('market_snapshot_all','standard') is None
        assert [r['kind'] for r in meter.opening('2026-12-14')['by_minute']]==[
            'calibration','realtime','snapshot','watched_chart']
    finally:
        await client.close()


async def test_distinct_or_unmarked_requests_do_not_join(monkeypatch):
    client = LiangmaiClient(Settings(_env_file=None,liangmai_token='test'))
    async def fake(*a, **kw):
        assert kw['attempts']==1
        await asyncio.sleep(.01)
        return dict(ok=True,_meta={'remoteCalls':1})
    monkeypatch.setattr(client,'_request',fake)
    requests = [minute(client,None), minute(client,True,full_code='000555.SZ'),
                minute(client,True,et='20261214093200'),
                client.chart_request('kline_vip_history',MINUTE,timeout=10,on_attempt=None)]
    for params in ({'interval':'5'}, {'st':None}):
        requests.extend([minute(client,None,**params),minute(client,True,**params)])
    results = await asyncio.gather(*requests)
    assert all(item['_meta']['remoteCalls']==1 for item in results)
