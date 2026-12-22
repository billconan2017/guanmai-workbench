import asyncio
from datetime import datetime, timedelta

import pytest

from app.chart_feed.snapshot_jobs import COOLDOWN, DAILY, SnapshotJobs
from app.services.data_evidence import SH

DAY = '2026-12-08'


class Clock:
    def __init__(self):
        self.now = datetime(2026,12,8,15,35,tzinfo=SH)

    def __call__(self):
        return self.now


async def finished(queue):
    await queue.drain()
    await asyncio.gather(*queue.active.values())


async def test_queued_http_marker_persists_and_twenty_readers_share_one_task(tmp_path):
    clock = Clock()
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def collect(name, day, *, daily):
        calls.append((name, day, daily))
        entered.set()
        await release.wait()
        return {'status':'ready'}

    # Simulate twenty requests in a different HTTP process from the scheduler leader.
    writer = SnapshotJobs(tmp_path, collect, clock)
    responses = await asyncio.gather(*(asyncio.to_thread(writer.request,'lhb-daily',DAY) for _ in range(20)))
    assert all(r['state'] == 'queued' for r in responses)
    assert calls == []
    leader = SnapshotJobs(tmp_path, collect, clock)
    await leader.drain()
    await entered.wait()
    assert writer.request('lhb-daily',DAY)['state'] == 'running'
    await leader.drain()
    release.set()
    await asyncio.gather(*leader.active.values())
    await leader.drain()
    assert calls == [('lhb-daily',DAY,False)]


async def test_failure_cooldown_and_backoff_survive_restart(tmp_path):
    clock = Clock()
    calls = []

    async def collect(name, day, *, daily):
        calls.append(clock.now)
        if len(calls) < 3:
            return {'status':'missing', 'retryable':True, 'reason':'上游暂时无数据'}
        return {'status':'partial', 'retryable':False}

    jobs = SnapshotJobs(tmp_path,collect,clock)
    jobs.request('auction-review', DAY)
    await finished(jobs)
    after = jobs.request('auction-review', DAY)
    assert after['state'] == 'retrying' and after['retry_after'] == COOLDOWN
    assert after['last_error'] == '上游暂时无数据'
    jobs = SnapshotJobs(tmp_path,collect,clock)
    clock.now += timedelta(seconds=COOLDOWN-1)
    await finished(jobs)
    assert len(calls) == 1
    clock.now += timedelta(seconds=1)
    await finished(jobs)
    assert jobs.request('auction-review', DAY)['retry_after'] == 2*COOLDOWN
    clock.now += timedelta(seconds=2*COOLDOWN)
    await finished(jobs)
    assert len(calls) == 3
    assert not list((jobs.root/'pending').iterdir())


async def test_daily_archive_once_after_1535_and_same_day_recovery(tmp_path):
    clock = Clock()
    calls = []
    checked = []

    async def collect(name, day, *, daily):
        calls.append((name,day,daily))
        return {'status':'partial','retryable':False}

    async def calendar():
        checked.append(clock.now)
        return [DAY]

    jobs = SnapshotJobs(tmp_path,collect,clock)
    clock.now -= timedelta(minutes=1)
    await jobs.schedule_close(calendar)
    await finished(jobs)
    assert not checked and not calls
    clock.now += timedelta(minutes=1)
    await jobs.schedule_close(calendar)
    await jobs.schedule_close(calendar)
    # 上游发布时间：capital-flow 15:40、intraday-monitor 20:10。15:35 只归档已发布的，
    # 其余保留 pending marker，到点由同一天后续 tick 补齐。
    late = {'capital-flow', 'intraday-monitor'}
    early = {name for name in DAILY if name not in late}
    while len(calls) < len(early):
        await finished(jobs)
    assert len(checked)==1 and set(calls)=={(name,DAY,True) for name in early}
    clock.now = datetime(2026,12,8,15,40,tzinfo=SH)
    while len(calls) < len(early)+1:
        await finished(jobs)
    clock.now = datetime(2026,12,8,20,10,tzinfo=SH)
    while len(calls) < len(DAILY):
        await finished(jobs)
    assert set(calls)=={(name,DAY,True) for name in DAILY}
    later = SnapshotJobs(tmp_path,collect,clock)
    clock.now += timedelta(hours=2)
    await later.schedule_close(calendar)
    # DAILY close jobs stay 'ready' for the same day; a restart must not re-pull
    # them (_due drops ready close markers), so nothing new is dispatched.
    await finished(later)
    assert len(calls) == len(DAILY)
    assert not list((later.root/'pending').iterdir())
    with pytest.raises(ValueError):
        jobs.request('capital-flow', DAY)


async def test_no_archive_on_holiday_or_next_day(tmp_path):
    clock = Clock()
    calls = []

    async def collect(name, day, *, daily):
        calls.append((day, daily))
        return {'status':'ready'}

    async def calendar():
        return ['2026-12-07','2026-12-09']

    jobs = SnapshotJobs(tmp_path,collect,clock)
    await jobs.schedule_close(calendar)
    await finished(jobs)
    jobs.request('capital-flow',DAY,daily=True)
    clock.now += timedelta(days=1)
    await finished(jobs)
    assert calls == []
    assert not list((jobs.root/'pending').iterdir())


async def test_midday_fill_and_close_archive_share_partition_lock(tmp_path):
    clock = Clock()
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def collect(name, day, *, daily):
        calls.append(daily)
        entered.set()
        await release.wait()
        return {'status':'ready'}

    jobs = SnapshotJobs(tmp_path,collect,clock)
    jobs.request('mood-snapshot',DAY)
    await jobs.drain()
    await entered.wait()
    jobs.request('mood-snapshot',DAY,daily=True)
    await jobs.drain()
    assert calls == [False]
    release.set()
    await asyncio.gather(*jobs.active.values())
    await finished(jobs)
    assert calls == [False,True]


async def test_term_in_flight_releases_task_and_rate_limits_restart(tmp_path):
    clock = Clock()
    entered = asyncio.Event()
    calls = []

    async def collect(*args, **kwargs):
        calls.append('start')
        if len(calls)==1:
            entered.set()
            await asyncio.Event().wait()
        return {'status':'ready'}

    jobs = SnapshotJobs(tmp_path,collect,clock)
    jobs.request('lhb-daily',DAY)
    await jobs.drain()
    await entered.wait()
    await jobs.stop()
    assert not jobs.active
    resumed = SnapshotJobs(tmp_path,collect,clock)
    await finished(resumed)
    assert len(calls)==1
    clock.now += timedelta(seconds=COOLDOWN)
    await finished(resumed)
    assert len(calls)==2


async def test_confirmed_holiday_does_not_reschedule_after_cooldown(tmp_path):
    clock = Clock()
    calls = []

    async def closed(name, day, *, daily):
        calls.append(day)
        return {'status':'missing', 'retryable':False, 'reason':'交易日历显示所选日期休市'}

    jobs = SnapshotJobs(tmp_path,closed,clock)
    jobs.request('lhb-daily',DAY)
    await finished(jobs)
    clock.now += timedelta(hours=3)
    jobs = SnapshotJobs(tmp_path,closed,clock)
    r = jobs.request('lhb-daily',DAY)
    assert r['state']=='unavailable' and r['reason']=='交易日历显示所选日期休市'
    assert r['retry_after']==0 and not list((jobs.root/'pending').iterdir())
    await finished(jobs)
    assert calls==[DAY]


async def test_late_read_after_success_and_deleted_partition_respects_cooldown(tmp_path):
    clock = Clock()
    calls = []
    path = tmp_path/DAY/'lhb-daily.parquet'

    async def success(name, day, *, daily):
        calls.append(day)
        path.parent.mkdir(exist_ok=True)
        path.touch()
        return {'status':'ready'}

    jobs = SnapshotJobs(tmp_path,success,clock)
    jobs.request('lhb-daily',DAY)
    await finished(jobs)
    assert jobs.request('lhb-daily',DAY)['state']=='ready'
    path.unlink()
    result=jobs.request('lhb-daily',DAY)
    assert result['state']=='queued' and result['retry_after']==300
    await finished(jobs)
    assert calls==[DAY]
    clock.now += timedelta(seconds=300)
    await finished(jobs)
    assert len(calls)==2 and path.exists()


async def test_jobs_registered_on_existing_asia_shanghai_scheduler(tmp_path):
    from app.chart_feed.collector import Collector
    from app.chart_feed.store import ParquetStore

    worker = Collector(store=ParquetStore(tmp_path/'chart_bars'))
    async def noop():
        pass
    worker.tick = worker.warm_periods = worker.archive_market_panels = worker.poll_market_panels = noop
    worker.start()
    try:
        jobs = {job.id:job for job in worker.scheduler.get_jobs()}
        close = jobs['market-panel-close']
        assert {'chart-bars','chart-periods','market-panel-backfill'} <= jobs.keys()
        assert str(close.trigger.timezone)=='Asia/Shanghai'
        assert close.next_run_time.strftime('%H:%M:%S')=='15:35:00'
        assert close.next_run_time.weekday()<5
        assert jobs['market-panel-backfill'].max_instances == 1
        assert jobs['local-history-gap'].max_instances == 1
    finally:
        await worker.stop()


async def test_new_key_advances_existing_leader_job_once(tmp_path):
    from app.chart_feed.collector import Collector
    from app.chart_feed.store import ParquetStore

    worker = Collector(store=ParquetStore(tmp_path/'chart_bars'))
    async def noop():
        pass
    worker.tick = worker.warm_periods = worker.poll_market_panels = noop
    worker.start()
    try:
        assert worker._elect()
        registered={j.id for j in worker.scheduler.get_jobs()}
        job=worker.scheduler.get_job('market-panel-backfill')
        far=worker.clock()+timedelta(seconds=45)
        job.modify(next_run_time=far)
        published=[]
        def notify():
            published.append(1)
            worker._wake_market_panels()
        queue=SnapshotJobs(tmp_path/'snapshots',noop,wake=notify)
        for _ in range(20):
            queue.request('lhb-daily',DAY)
        # The HTTP caller has not executed the worker or created an independent task.
        assert published==[1] and job.next_run_time==far
        await asyncio.sleep(0)
        assert job.next_run_time<far-timedelta(seconds=40)
        assert {j.id for j in worker.scheduler.get_jobs()}==registered
    finally:
        await worker.stop()


async def test_preopen_auction_does_not_consume_post_matching_retry_or_need_page_visit(tmp_path):
    now=datetime.fromisoformat('2026-12-11T08:00:00+08:00')
    calls=[]
    async def collect(name, day, **extra):
        calls.append((name,day))
        return {'status':'ready'}
    jobs=SnapshotJobs(tmp_path,collect,clock=lambda:now)
    day='2026-12-11'
    async def calendar():return [day]
    assert jobs.request('auction-review',day)['state']=='waiting_auction'
    marker,state=jobs._paths('auction-review',day,False)
    jobs._save(state,{'state':'retrying','checked_at':now.isoformat(),'next_at':now.timestamp()+14400,'attempts':13})
    marker.parent.mkdir(parents=True,exist_ok=True)
    marker.touch()
    await jobs.schedule_auction(calendar)
    assert jobs._due()==[]
    now=now.replace(hour=9,minute=26,second=15)
    await jobs.schedule_auction(calendar)
    await jobs.drain()
    await asyncio.gather(*jobs.active.values())
    await jobs.schedule_auction(calendar)
    assert calls==[('auction-review',day)]
    assert jobs._read(state)['attempts']==1
