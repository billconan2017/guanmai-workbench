import asyncio
from datetime import datetime

from fastapi import FastAPI
import httpx

from app.chart_feed.period_warmer import LIVE_PERIODS, WATCH_PERIODS, PeriodWarmer
from app.services.data_evidence import SH


CALENDAR = ['2026-12-03', '2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10']


async def test_startup_three_trading_days_and_daily_refresh_uses_frozen_pool():
    calls = []
    origins = []

    async def universe(today, prior):
        origins.append((today, prior))
        return ['000555'], ['000555', '600198', None]

    async def fetch(*key):
        calls.append(key)

    warmer = PeriodWarmer(fetch, universe)
    now = datetime(2026, 12, 9, 10, 2, tzinfo=SH)
    await warmer.poll(now, CALENDAR)
    await asyncio.gather(*warmer.workers)
    assert calls == [('000555', day, period) for day in reversed(CALENDAR[2:5]) for period in WATCH_PERIODS] + [
        ('600198', '2026-12-09', period) for period in LIVE_PERIODS]
    calls.clear()
    await warmer.poll(now.replace(minute=3), CALENDAR)
    await asyncio.gather(*warmer.workers)
    assert calls == []
    assert origins == [('2026-12-09','2026-12-08')]

    for h in (12,16):
        await warmer.poll(now.replace(hour=h), CALENDAR)
    await warmer.poll(now.replace(day=12), CALENDAR + ['2026-12-12'])
    assert len(origins) == 1
    await warmer.close()


async def test_startup_before_open_prefetches_past_three_sessions_only():
    keys = []

    async def universe(today, prior):
        assert prior == '2026-12-08'
        return ['000555'], ['600198']

    async def fetch(*args):
        keys.append(args)

    warmer = PeriodWarmer(fetch, universe)
    await warmer.poll(datetime(2026, 12, 9, 9, 0, tzinfo=SH), CALENDAR)
    await asyncio.gather(*warmer.workers)
    assert {(code, day) for code, day, _ in keys} == {('000555', d) for d in CALENDAR[1:4]}
    await warmer.close()


async def test_watches_precede_scheduled_keys_and_coalesce_even_when_running():
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def fetch(*key):
        calls.append(key)
        if len(calls) <= 2:
            if len(calls) == 2:
                started.set()
            await release.wait()
        if key[-1] == '1h':
            raise TimeoutError()

    warmer = PeriodWarmer(fetch)
    warmer.enqueue('600198','2026-12-08',WATCH_PERIODS,priority=1)
    await asyncio.wait_for(started.wait(),1)
    warmer.enqueue('000555','2026-12-08',WATCH_PERIODS,priority=0)
    warmer.enqueue('600198','2026-12-08',WATCH_PERIODS,priority=1)
    warmer.enqueue('000555','2026-12-08',WATCH_PERIODS,priority=0)
    release.set()
    await asyncio.gather(*warmer.workers)
    assert [key[0] for key in calls] == ['600198'] * 2 + ['000555'] * 4 + ['600198'] * 2
    assert len(calls) == len(set(calls))
    await warmer.close()


async def test_chart_watch_queues_only_on_acceptance_and_returns_before_prefetch(monkeypatch):
    from app.routers import chart_feed
    entered = asyncio.Event()
    waiting = asyncio.Event()

    async def fetch(*key):
        entered.set()
        await waiting.wait()

    warmer = PeriodWarmer(fetch)
    status = 'queued'
    async def watch(code, day):
        return dict(code=code, day=day, status=status, lease_seconds=180)

    monkeypatch.setattr(chart_feed.collector, 'watch', watch)
    monkeypatch.setattr(chart_feed.collector, 'warm_watch', lambda c,d:warmer.enqueue(c,d,WATCH_PERIODS,0))
    app = FastAPI()
    app.include_router(chart_feed.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        for status in ('limited','closed','queued'):
            r = await asyncio.wait_for(client.post('/api/workbench/chart-watch', params={
                'code':'000555','date':'2026-01-09'}), 1)
            assert r.status_code == 200
            assert r.json()['status'] == status
            if status != 'queued':
                assert not warmer.workers
        await asyncio.wait_for(entered.wait(), 1)
        assert len(warmer.active)==2
    await warmer.close()
    assert not warmer.pending and not warmer.active and not warmer.workers


async def test_status_keeps_collector_fields_and_reports_period_cache(monkeypatch):
    from app.chart_feed import period_cache
    from app.datahub.inventory import inventory
    from app.routers import chart_feed

    async def collector_status():
        return {'running':True,'limits':{'automatic_codes':8}}

    expected = dict(hits=3, misses=1, entries=2, evictions=0, hit_rate=0.75, avg_miss_ms=50, upstream_calls=1)
    monkeypatch.setattr(chart_feed.collector, 'feed_status', collector_status)
    monkeypatch.setattr(period_cache, 'cache_status', lambda:expected)
    datasets=[{'dataset':'wb_market_minute','local_rows':4500,'source':'local'}]
    monkeypatch.setattr(inventory, 'read', lambda:datasets)
    status=await chart_feed.feed_status()
    live=status.pop('session_hot')
    assert status == {'running':True,'limits':{'automatic_codes':8},'period_cache':expected,'datasets':datasets}
    assert set(live)=={'day','market_codes','symbols','clients','replay_events','symbol_limit'}
    assert 0<=live['symbols']<=live['symbol_limit']==32
    assert live['market_codes']>=0 and live['clients']>=live['symbols']
    assert live['replay_events']==16


async def test_watch_can_fill_but_scheduled_and_idle_reads_never_fetch_remotely():
    local, watch = [], []
    async def universe(*_):
        return ['000555'], ['600198']
    async def local_read(*key):
        local.append(key)
    async def watch_read(*key):
        watch.append(key)
    w = PeriodWarmer(local_read, universe, watch_fetch=watch_read)
    now = datetime(2026,12,9,13,34,tzinfo=SH)
    await w.poll(now,CALENDAR)
    await asyncio.gather(*w.workers)
    n = len(local)
    await w.poll(now,CALENDAR)
    assert not watch and len(local) == n
    w.enqueue('600198','2026-12-09',WATCH_PERIODS,priority=0)
    await asyncio.gather(*w.workers)
    await w.poll(now,CALENDAR)
    await asyncio.gather(*w.workers)
    assert len(watch) == len(WATCH_PERIODS) and len(local) > n
    await w.close()
