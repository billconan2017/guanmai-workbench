import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from app.chart_feed import local_minutes, period_cache
from app.chart_feed.period_cache import PeriodCache
from app.chart_feed.period_store import PeriodStore
from app.services.data_evidence import SH

DAY = '2026-12-08'
NOW = datetime(2026, 12, 9, 10, tzinfo=SH)


def panel(code, day, complete):
    gaps = dict(missing_days=[] if complete else [day], missing_times=[], count=int(not complete))
    return dict(code=code, adjustment='n', day=day, status='ready' if complete else 'missing',
                gaps=gaps, days=[dict(day=day, items=[dict(t=day+' 09:30:00', o=1,c=1,h=1,l=1)])] if complete else [])


class Gateway:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.ok = True
        self.calls = 0

    async def chart_request(self, api, params, *, timeout, on_attempt):
        on_attempt()
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return dict(ok=self.ok, code='network_error' if not self.ok else 200)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    gateway = Gateway()
    clock = [NOW]
    persisted = {}
    cache = PeriodCache(PeriodStore(tmp_path), gateway, clock=lambda: clock[0])

    async def read(code, day, now, **kwargs):
        return persisted.get((code,day), panel(code,day,False))

    async def fill(code, day, now, upstream, *, cached_body):
        await upstream('kline_vip_history', {'full_code':code})
        persisted[code,day] = panel(code,day,True)
        return await read(code, day, now)

    monkeypatch.setattr(local_minutes, 'local_five', read)
    monkeypatch.setattr(local_minutes, 'backfill_five', fill)
    return cache, gateway, persisted, clock


async def test_twenty_same_key_one_upstream_and_nineteen_joined_background_fills(rig):
    service, gateway, _, _ = rig
    tasks = [asyncio.create_task(service.resolve('000555',DAY,'five','n')) for _ in range(20)]
    await asyncio.wait_for(gateway.entered.wait(), .5)
    async with asyncio.timeout(.4):
        while service.joined < 19:
            await asyncio.sleep(.001)
    results = await asyncio.wait_for(asyncio.gather(*tasks),.15)
    assert all(r['status']=='missing' and r['available_from'] is None and r['reason'] and r['cache']['bars']==0 for r in results)
    gateway.release.set()
    await asyncio.gather(*service.tasks.values())
    again = await service.resolve('000555',DAY,'five','n')
    assert again['status']=='ready' and again['cache']['bars']==1
    assert service.status()['upstream_calls'] == gateway.calls == 1
    assert service.status()['recent_keys'] == [('000555',DAY,'five','n')]
    assert service.store.read('000555','five',DAY)[1]['warehouse_checked']


async def test_full_warehouse_bypasses_render_cache_and_even_blocked_upstream(rig, monkeypatch):
    service, _, rows, _ = rig
    rows['000555',DAY] = panel('000555',DAY,True)
    monkeypatch.setattr(service.store,'read',lambda *_: pytest.fail('local hit accessed period cache'))
    result = await service.resolve('000555',DAY,'five','n')
    assert result['cache']['hit'] and service.upstream_calls == 0


async def test_missing_http_is_bounded_and_task_continues_after_response(rig, monkeypatch):
    from app.routers.workbench import router
    service, gateway, _, _ = rig
    monkeypatch.setattr(period_cache,'resolve_period',service.resolve)
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as client:
        path = '/api/workbench/chart-period/600198'
        params = dict(day=DAY,period='five',view='chart')
        response = await asyncio.wait_for(client.get(path,params=params), .8)
        assert response.status_code==200 and response.json()['status']=='missing'
        assert response.json()['retry_after']==2 and response.headers['X-Data-Gaps']=='1'
        assert response.json()['cache']['stale']
        gateway.release.set()
        await asyncio.gather(*service.tasks.values())
        response = await client.get(path,params={**params,'view':'signal'})
        assert response.json()['cache']['hit'] and response.headers['X-Data-Gaps']=='0'
        assert len(service.status()['recent_keys']) == service.upstream_calls == 1


async def test_offline_negative_cache_is_user_visible_and_private(rig):
    service, gateway, _, _ = rig
    gateway.ok = False
    gateway.release.set()
    for _ in range(4):
        result = await service.resolve('600198',DAY,'five','n')
        assert result['status']=='missing' and result['cache']['stale']
    await asyncio.gather(*service.tasks.values())
    error, = service.status()['last_errors']
    assert error['key'] == ('600198',DAY,'five','n') and error['attempts']==1
    assert 'network_error' in error['reason'] and service.upstream_calls==1


async def test_idle_warm_read_has_no_upstream(rig):
    service, gateway, _, _ = rig
    for _ in range(3):
        await service.resolve('600198',DAY,'five','n',local_only=True)
    assert not gateway.entered.is_set() and not service.tasks and service.upstream_calls == 0


async def test_verified_partial_history_permanent_live_refresh_returns_stale(rig):
    service, gateway, rows, clock = rig
    for day in (DAY,NOW.date().isoformat()):
        b = panel('000555',day,True)
        b.update(status='partial', gaps=dict(missing_days=[day],missing_times=[day+' 10:00:00'],count=1))
        rows['000555',day] = b
        service.store.write('000555','five',day,b,source='upstream',source_api='kline_vip_history',
                            fetched_at=NOW.isoformat(),warehouse_checked=True)
    clock[0] += timedelta(seconds=16)
    h = await service.resolve('000555',DAY,'five','n')
    assert h['status']=='partial' and not h['cache']['stale']
    r = await service.resolve('000555',NOW.date().isoformat(),'five','n')
    assert r['status']=='partial' and r['cache']['stale'] and r['cache']['bars']==1
    await gateway.entered.wait()
    gateway.release.set()
    await asyncio.gather(*service.tasks.values())
    assert gateway.calls == 1


async def test_slow_local_read_also_respects_http_budget(rig, monkeypatch):
    service, _, rows, _ = rig
    release = asyncio.Event()
    async def slow(code, day, now, **kwargs):
        await release.wait()
        return panel(code, day, True)
    monkeypatch.setattr(local_minutes,'local_five',slow)
    result = await asyncio.wait_for(service.resolve('000555',DAY,'five','n'), .8)
    assert result['status']=='warming' and result['retry_after']==2
    release.set()
    await asyncio.gather(*service.slow_reads)
    assert not service.slow_reads and service.upstream_calls == 0
    assert (service.hits,service.misses,service.warming_responses)==(0,1,1)

async def test_old_window_returned_during_backfill_counts_as_a_miss(rig):
    service, gateway, rows, _ = rig
    local = panel('000555','2026-12-01',True)
    local.update(status='partial',gaps=dict(missing_days=[DAY],missing_times=[],count=1))
    rows['000555',DAY] = local
    gateway.release.set()
    gateway.ok = False
    result = await service.resolve('000555',DAY,'five','n')
    assert result['status']=='partial' and result['cache']['bars']==1
    assert not result['cache']['hit'] and service.misses==1 and service.hits==0
    await asyncio.gather(*service.tasks.values())


async def test_partial_partition_visible_while_slower_archive_runs(rig,monkeypatch):
    service, _, _, _ = rig
    stock='600198'
    release=asyncio.Event()
    frame=panel(stock,DAY,True)
    frame.update(status='partial',available_from=DAY,gaps=dict(count=1,missing_days=[DAY],missing_times=[DAY+' 10:00:00']))
    async def slow(*args,on_partition):
        on_partition(frame)
        await release.wait()
        return frame
    monkeypatch.setattr(local_minutes,'local_five',slow)
    service._error((stock,DAY,'five','n'),'offline')
    out=await asyncio.wait_for(service.resolve(stock,DAY,'five','n'),.85)
    assert out['status']=='partial' and out['cache']['bars']==1 and out['available_from']==DAY
    assert out['cache']['stale'] and out['retry_after']==2
    release.set()
    await asyncio.gather(*service.slow_reads)
    assert service.upstream_calls==0


async def test_checked_cache_never_displaces_available_rows_with_empty_warehouse(rig):
    service, gateway, _, _ = rig
    b=panel('000555',DAY,True)
    b.update(through_day=DAY,status='partial',gaps=dict(count=1,missing_days=[DAY],missing_times=[]))
    service.store.write('000555','five',DAY,b,source='upstream',source_api='kline_vip_history',
                        fetched_at=NOW.isoformat(),warehouse_checked=True)
    out=await service.resolve('000555',DAY,'five','n')
    assert out['status']=='partial' and out['cache']['bars']==1
    assert out['days'][0]['items'][0]['t'].startswith(DAY) and out['available_from']==DAY
    assert gateway.calls==0
