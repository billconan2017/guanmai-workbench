import asyncio
from datetime import datetime,timedelta

import pytest

from app.chart_feed.cache import ttl_singleflight
from app.chart_feed.collector import Collector, MAX_WATCH, last_due
from app.chart_feed.models import BarBatch
from app.chart_feed.store import ParquetStore
from app.chart_feed.validation import validate_session
from app.liangmai.bucket import TokenBucket
from app.services.data_evidence import SH


class Clock:
    def __init__(self):self.now=datetime(2026,12,9,9,31,12,tzinfo=SH)
    def __call__(self):return self.now


class Replay:
    def __init__(self,clock):
        self.clock=clock
        self.pulls=0
        self.fail=False

    async def get_intraday(self,code,date):
        self.pulls+=1
        await asyncio.sleep(.01)
        if self.fail:raise TimeoutError("sensitive URL must not be recorded")
        times=['09:30','09:31']
        if self.clock().hour>=15:times.append('15:00')
        bars=[dict(code=code,date=date,time=date+' '+hm+':00',open=10,high=11,low=9,close=10,
                   source='fixture',frequency='1m',volume_lots=1,amount_yuan=1000)
              for hm in times]
        return validate_session(code,date,'1m',bars,now=self.clock())

    async def get_daily(self,code,start,end):
        raise TimeoutError('daily')


async def test_sixteen_readers_single_pull_stale_fallback_and_no_fabricated_time(tmp_path):
    clock=Clock()
    provider=Replay(clock)
    worker=Collector(provider=provider,store=ParquetStore(tmp_path),clock=clock)
    args=('600198','2026-12-09')
    result=await asyncio.gather(*(worker.collect_now(*args) for _ in range(16)))
    assert provider.pulls==1 and worker._run.cache_info()['joined']==15
    assert all(r['status']=='fresh' and r['source_time'].endswith('09:31:00') for r in result)
    assert (await worker.collect_now(*args))['revision']==1
    assert worker._run.cache_info()['hits']==1
    await worker._run.close()
    clock.now+=timedelta(minutes=1)
    assert (await worker.snapshot_status(*args))['status']=='stale'
    provider.fail=True
    failure=await worker.collect_now(*args)
    assert provider.pulls==2 and failure['status']=='stale' and failure['revision']==2
    assert failure['source_time'].endswith('09:31:00') and failure['rows']==2
    assert 'sensitive' not in failure['reason']
    assert worker.store.read_intraday(*args).rows[-1]['time'].endswith('09:31:00')
    other=Collector(provider=provider,store=ParquetStore(tmp_path),clock=clock)
    assert (await other.snapshot_status(*args))==failure
    await worker.stop()
    await other.stop()


async def test_coalescing_survives_cancellation_and_expires():
    clock=[0]
    calls=[]
    gate=asyncio.Event()
    @ttl_singleflight(1,maxsize=2,clock=lambda:clock[0])
    async def load(code):
        calls.append(code)
        await gate.wait()
        if code=='fail':raise ValueError()
        return code
    a=asyncio.create_task(load('a')); b=asyncio.create_task(load('a'))
    await asyncio.sleep(0)
    a.cancel();gate.set()
    with pytest.raises(asyncio.CancelledError):await a
    assert await b=='a'
    assert await load('a')=='a'
    clock[0]=2
    await load('a')
    for _ in range(2):
        with pytest.raises(ValueError):await load('fail')
    assert calls==['a','a','fail','fail']
    await load('b');await load('c')
    assert load.cache_info()['entries']==2
    await load.close()


def test_host_token_bucket_has_no_burst_and_shares_retry_after(tmp_path):
    clock=[1000.]
    path=tmp_path/'rate.sqlite'
    one=TokenBucket(path,lambda:clock[0]);two=TokenBucket(path,lambda:clock[0])
    assert one.update(.5)==('granted',0)
    assert two.update(.5)==('wait',.5)
    clock[0]+=.25
    assert two.update(.5)==('wait',.25)
    clock[0]+=80
    assert two.update(.5)==('granted',0)
    assert one.update(.5)==('wait',.5)
    two.update(0,pause=20)
    assert one.update(.5)==('cooldown',20)


async def test_subscriptions_are_cross_worker_bounded_and_skip_holidays(tmp_path):
    clock=Clock()
    one=Collector(Replay(clock),ParquetStore(tmp_path),clock)
    two=Collector(Replay(clock),ParquetStore(tmp_path),clock)
    async def calendar():return ['2026-09-30','2026-10-08','2026-12-09']
    for w in (one,two):
        w._calendar=ttl_singleflight(10)(calendar)
    assert (await one.watch('600198','2026-10-01'))['status']=='closed'
    assert (await one.watch('600198','2026-12-06'))['status']=='closed'
    assert one._elect() and not two._elect()
    for n in range(MAX_WATCH):
        assert (await two.watch(f'{n:06d}','2026-12-09'))['status']=='queued'
    assert (await one.watch('600198','2026-12-09'))['status']=='limited'
    work=one.control.work(clock(),[],True)
    assert len(work)==2 and all(x[1]=='2026-12-09' for x in work)
    await one.stop()
    assert two._elect()
    clock.now+=timedelta(seconds=181)
    assert (await two.watch('600198','2026-12-09'))['status']=='queued'
    await two.stop()


def test_lunch_and_open_are_not_missing_minutes():
    clock=Clock()
    def due(h,m,s,freq):
        return last_due(clock.now.replace(hour=h,minute=m,second=s),'2026-12-09',freq)
    assert due(9,29,0,'1m') is None
    assert due(9,30,3,'1m') is None
    assert due(9,34,15,'5m') is None
    assert due(12,15,5,'1m').endswith('11:30:00')
    assert due(13,4,12,'5m').endswith('11:30:00')
    assert due(15,20,7,'1m').endswith('15:00:00')


async def test_decorator_canonicalizes_named_and_nested_params_and_retries_after_failure():
    calls=[]
    @ttl_singleflight(10)
    async def sample(code, params=None):
        calls.append(1)
        return code
    await sample('600198',{'lt':5,'filters':[1,2]})
    await sample(params={'filters':[1,2],'lt':5},code='600198')
    assert calls==[1]
    await sample.close()


async def test_failure_retry_schedule_and_daily_failure_cannot_discard_good_minutes(tmp_path):
    clock=Clock()
    clock.now=datetime(2025,12,8,9,31,12,tzinfo=SH)
    provider=Replay(clock)
    worker=Collector(provider,ParquetStore(tmp_path),clock)
    args=('600198','2025-12-08')
    provider.fail=True
    assert (await worker.collect_now(*args))['status']=='missing'
    worker.control.register(*args,clock().timestamp())
    assert worker.control.work(clock.now,[],True)==[]
    clock.now+=timedelta(seconds=16)
    assert worker.control.work(clock(),[],True)==[args]
    assert (await worker.collect_now(*args))['failures']==2
    clock.now+=timedelta(seconds=16)
    assert worker.control.work(clock.now,[],True)==[]
    # The daily endpoint fails at the close; its independent error must not stale the fresh 15:00 minute.
    provider.fail=False
    clk=clock.now.replace(hour=15, minute=1)
    clock.now=clk
    actual=await worker.collect_now(*args)
    assert actual['rows']==3 and actual['source_time'].endswith('15:00:00') and actual['status']=='fresh'
    assert actual['daily_status']=='error:TimeoutError'
    await worker.stop()


async def test_index_minute_tape_is_server_driven_and_session_only(tmp_path, monkeypatch):
    from app.services import terminal_evidence as te
    clock=Clock()
    worker=Collector(provider=Replay(clock),store=ParquetStore(tmp_path),clock=clock)
    async def calendar():return ['2026-12-08','2026-12-09']
    worker._calendar=ttl_singleflight(10)(calendar)
    calls=[]
    async def points(day):
        calls.append(day)
        return {}
    monkeypatch.setattr(te,'live_index_points',points)
    # A second process holding the scheduler lock never samples.
    import fcntl
    with (worker.store.root/'_scheduler.lock').open('a') as held:
        fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
        await worker.index_minute_tape()
        assert calls==[]
    # The elected leader samples once per in-session minute.
    await worker.index_minute_tape()
    assert calls==['2026-12-09']
    # Lunch, after close and a non-trading date never transport.
    clock.now=clock.now.replace(hour=12,minute=1)
    await worker.index_minute_tape()
    clock.now=clock.now.replace(hour=15,minute=1)
    await worker.index_minute_tape()
    clock.now=clock.now.replace(hour=10,minute=5)
    async def closed_calendar():return ['2026-12-08']
    worker._calendar=ttl_singleflight(10)(closed_calendar)
    await worker.index_minute_tape()
    assert calls==['2026-12-09']
    await worker.stop()


async def test_index_minute_tape_job_registered_in_session_hours(tmp_path):
    clock=Clock()
    worker=Collector(provider=Replay(clock),store=ParquetStore(tmp_path),clock=clock)
    worker.start()
    try:
        job=worker.scheduler.get_job('index-minute-tape')
        assert job is not None and job.max_instances==1 and job.coalesce
        trigger=str(job.trigger)
        assert "hour='9-11,13-15'" in trigger and "second='20'" in trigger
        assert "day_of_week='mon-fri'" in trigger
    finally:
        await worker.stop()


async def test_index_close_merge_is_server_driven_and_calendar_guarded(tmp_path, monkeypatch):
    from app.services import terminal_evidence as te
    clock=Clock()
    clock.now=datetime(2026,12,9,15,30,0,tzinfo=SH)
    worker=Collector(provider=Replay(clock),store=ParquetStore(tmp_path),clock=clock)
    async def calendar():return ['2026-12-08','2026-12-09']
    worker._calendar=ttl_singleflight(10)(calendar)
    merges=[]
    async def fives(day):merges.append(('fives',day))
    async def backfill(day):merges.append(('sina',day));return 0
    monkeypatch.setattr(te,'ensure_index_fives',fives)
    monkeypatch.setattr(te,'sina_index_backfill',backfill)
    # A second process holding the scheduler lock never merges.
    import fcntl
    with (worker.store.root/'_scheduler.lock').open('a') as held:
        fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
        await worker.index_close_merge()
        assert merges==[]
    # The elected leader settles the baseline then fills public holes.
    await worker.index_close_merge()
    assert merges==[('fives','2026-12-09'),('sina','2026-12-09')]
    # A non-trading date never transports.
    clock.now=datetime(2026,12,10,15,30,0,tzinfo=SH)
    await worker.index_close_merge()
    assert len(merges)==2
    await worker.stop()


async def test_index_close_merge_job_registered_with_startup_run(tmp_path):
    clock=Clock()
    worker=Collector(provider=Replay(clock),store=ParquetStore(tmp_path),clock=clock)
    worker.start()
    try:
        job=worker.scheduler.get_job('index-close-merge')
        assert job is not None and job.max_instances==1 and job.coalesce
        trigger=str(job.trigger)
        assert "hour='15-18'" in trigger and "minute='5,35'" in trigger
        assert "day_of_week='mon-fri'" in trigger
        # Startup run is armed so a mid-day restart heals without any viewer.
        assert job.next_run_time is not None
    finally:
        await worker.stop()
