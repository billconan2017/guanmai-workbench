"""No network, no committed trades or production database for panel tests."""
import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.services import five_level, indicator, viewed_quote as view
from app.services.data_evidence import SH
from app.chart_feed.collector import Collector
from app.chart_feed.store import ParquetStore


@pytest.fixture
def clock(monkeypatch):
    now=[datetime(2026,12,18,10,10,10,tzinfo=SH)]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return now[0]
    monkeypatch.setattr(view,'datetime',Clock)
    monkeypatch.setattr(view,'trading_day',AsyncMock(return_value=('open',None)))
    for field in ('_cache','_inflight','_view_batches','_panel_cooldown'):
        monkeypatch.setattr(view,field,OrderedDict())
    for service in (five_level,indicator):
        monkeypatch.setattr(service,'datetime',Clock)
        service.reset()
    yield now
    for service in (five_level,indicator):
        service.reset()


def sample(clock):
    ts=clock[0].isoformat()
    return dict(ok=True,data=dict(t=ts,time=ts,ps=[10]*5,pb=[10]*5,lb=1.2))


@pytest.mark.parametrize('service',[five_level,indicator])
async def test_cold_local_does_not_wait_for_remote_and_merges_clicks(service,clock,monkeypatch):
    release=asyncio.Event()
    calls=[]
    async def slow(code):
        calls.append(code)
        await release.wait()
        return sample(clock)
    monkeypatch.setattr(service,'_upstream',slow)
    initial=await asyncio.wait_for(asyncio.gather(*[service.local('600198') for _ in range(20)]),.5)
    assert all(r['status']=='warming' and r['as_of'] is None and not r['fetched_live'] for r in initial)
    assert calls==['600198']
    release.set()
    await service._inflight['600198']
    result=await service.local('600198')
    assert result['status']=='ready' and not result['stale']
    assert result['as_of']==clock[0].isoformat() and result['src_chain'][-1]=='local_cache'
    assert calls==['600198']
    clock[0]+=timedelta(seconds=service.STALE_MAX+1)
    assert (await service.local('600198'))['status']!='ready'


@pytest.mark.parametrize('service',[five_level,indicator])
async def test_off_hours_and_holiday_never_schedule_remote(service,clock,monkeypatch):
    call=AsyncMock()
    monkeypatch.setattr(service,'_upstream',call)
    clock[0]=clock[0].replace(hour=12)
    assert (await service.local('600198'))['status']=='missing'
    clock[0]=clock[0].replace(hour=10)
    assert (await service.local('600198','2026-12-17'))['status']=='missing'
    monkeypatch.setattr(view,'trading_day',AsyncMock(return_value=('closed',None)))
    assert (await service.local('600198'))['status']=='missing'
    assert not service._inflight
    call.assert_not_called()


async def test_previous_day_reply_and_failure_never_look_fresh(clock,monkeypatch):
    old=sample([clock[0]-timedelta(days=1)])
    upstream=AsyncMock(side_effect=[old,dict(ok=False)])
    monkeypatch.setattr(five_level,'_upstream',upstream)
    await five_level.local('600198')
    await five_level._inflight['600198']
    assert (await five_level.local('600198'))['status']=='missing'
    await five_level.local('000837')
    await five_level._inflight['000837']
    assert (await five_level.local('000837'))['status']=='missing'
    assert upstream.await_count==2


async def test_quote_get_cold_click_is_local_and_batched(clock,monkeypatch):
    release=asyncio.Event()
    recorded=[]
    async def delayed(day,codes,started):
        recorded.append(tuple(codes))
        await release.wait()
    monkeypatch.setattr(view,'refresh',delayed)
    monkeypatch.setattr(view,'_backoff_until',0)
    frames=await asyncio.wait_for(asyncio.gather(*[view.local(c) for c in ('600198','000837','600198')]),.5)
    assert all(f['state']=='warming' and f['poll_after_seconds']==2 for f in frames)
    release.set()
    await asyncio.wait_for(asyncio.gather(*view._inflight.values()),.5)
    assert recorded==[('600198','000837')]


async def test_reference_receipts_only_on_leader_and_scheduled_exchange_times(tmp_path,clock,monkeypatch):
    from app.youzi import local_panels
    from app.services import sector_catalog,trader_styles
    jobs=[AsyncMock(),AsyncMock(),AsyncMock()]
    for (module,attr),job in zip([(local_panels,'collect'),(sector_catalog,'refresh'),(trader_styles,'ensure')],jobs):
        monkeypatch.setattr(module,attr,job)
    worker=Collector(store=ParquetStore(tmp_path),clock=lambda:clock[0])
    monkeypatch.setattr(worker,'_elect',lambda:False)
    await worker.collect_local_panels()
    assert not any(j.called for j in jobs)
    monkeypatch.setattr(worker,'_elect',lambda:True)
    monkeypatch.setattr(worker,'_calendar',AsyncMock(return_value=['2026-12-18']))
    await worker.collect_local_panels()
    assert [j.await_count for j in jobs]==[1,0,0]
    for hour,minute in [(8,30),(15,50)]:
        clock[0]=clock[0].replace(hour=hour,minute=minute)
        await worker.collect_local_panels()
    assert [j.await_count for j in jobs]==[3,2,2]
    monkeypatch.setattr(worker,'_calendar',AsyncMock(return_value=[]))
    await worker.collect_local_panels()
    assert [j.await_count for j in jobs]==[4,2,2]
    clock[0]+=timedelta(days=1)
    await worker.collect_local_panels()
    assert [j.await_count for j in jobs]==[4,2,2]
