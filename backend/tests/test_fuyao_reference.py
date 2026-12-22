from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.main import app
from app.chart_feed import fuyao_jobs as jobs
from app.adapters.fuyao import SH


def test_reference_jobs_independent():
    owner = SimpleNamespace(scheduler=AsyncIOScheduler(timezone=SH))
    jobs.register(owner)
    registered = owner.scheduler.get_jobs()
    assert len(registered) == 8
    auction = next(job for job in registered if job.id == 'fuyao-auction-0926')
    assert auction.trigger.get_next_fire_time(None, datetime(2026,12,20,tzinfo=SH)) == datetime(
        2026,12,21,9,26,5,tzinfo=SH)


async def test_holiday_unknown_and_elected(monkeypatch,tmp_path):
    monkeypatch.setenv("GUANMAI_FUYAO_ROOT", str(tmp_path))
    wire = AsyncMock(return_value=dict(status='ready',count=50))
    monkeypatch.setattr(jobs.fuyao_panels,'collect',wire)
    owner = SimpleNamespace(clock=lambda:datetime(2026,12,21,9,26,tzinfo=SH),
        _elect=lambda:True, _calendar=AsyncMock(return_value=['2026-12-18','2026-12-22']))
    assert await jobs.run(owner,'auction') is None
    owner._calendar=AsyncMock(return_value=[])
    assert (await jobs.run(owner,'auction'))['reason']=='calendar_unknown'
    wire.assert_not_awaited()
    owner._calendar=AsyncMock(return_value=['2026-12-21'])
    result=await jobs.run(owner,'auction')
    assert result['status']=='ready' and result['count']==50
    wire.assert_awaited_once_with('auction','2026-12-21')


async def test_pages_are_local_only(monkeypatch,tmp_path):
    monkeypatch.setenv("GUANMAI_FUYAO_ROOT", str(tmp_path))
    monkeypatch.setenv("GUANMAI_FUYAO_DAILY_ROOT", str(tmp_path/'dump'))
    wire = AsyncMock(side_effect=AssertionError("GET must never acquire credentials"))
    monkeypatch.setattr(jobs.fuyao_panels,'collect',wire)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as c:
        for mode in ('live','review','workbench'):
            base = '/api/'+mode+'/fuyao/'
            for kind in ('benchmark','auction','limit_up'):
                raw=await c.get(base+kind,params={'day':'2025-12-18'})
                assert raw.status_code==200 and raw.json()['status']=='missing'
            assert (await c.get(base+'daily/000001')).json()['archive_selected']
            assert (await c.get(base+'daily/notacode')).status_code==422
            assert (await c.get(base+'status?day=2025-12-18')).json()['daily']['status']=='missing'
    wire.assert_not_awaited()


async def test_unanchored_review_uses_stored_calendar_only(monkeypatch):
    from app.services import market_session
    local = AsyncMock(return_value={'today':'2026-12-20','state':'closed','display_date':'2026-12-18'})
    monkeypatch.setattr(market_session,'status',local)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as c:
        response=await c.get('/api/review/trading-calendar')
        assert response.json()['display_date']=='2026-12-18'
    local.assert_awaited_once_with()
