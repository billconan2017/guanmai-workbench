import asyncio
from datetime import datetime,timedelta
from types import SimpleNamespace
import pytest
from app.services.data_evidence import SH
from app.services import market_feed as feed,workbench as wb
from app.services.paper_account import market_gate

NOW=datetime(2026,11,27,13,12,tzinfo=SH)
DAY=NOW.date().isoformat()


def quotes(stamp):
    return [dict(dm=f'{i:06d}',p=10,v=1,pc=1,t=stamp.isoformat()) for i in range(1000)]


def test_watermark_does_not_advance_with_one_fresh_or_duplicate_quote():
    old=NOW-timedelta(seconds=121)
    rows=quotes(old)
    rows[0]['t']=NOW.isoformat()
    rows.extend([rows[0]]*1000)
    assert feed.market_stamp(rows,NOW)==old
    assert feed.market_stamp(rows[:999],NOW) is None


async def test_concurrent_consumers_share_persist_and_reject_regression(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return NOW
    calls=[];saved=[]
    async def request(*args,**kw):
        calls.append(args)
        await asyncio.sleep(.001)
        return {'ok':True,'data':quotes(NOW-timedelta(seconds=100))}
    async def latest(day):return {'payload':quotes(NOW-timedelta(seconds=45))}
    async def save(api,day,r):
        saved.append(r)
        return {'status':'local'}
    monkeypatch.setattr(feed,'datetime',Clock)
    monkeypatch.setattr(feed,'_lock',asyncio.Lock())
    monkeypatch.setattr(feed,'_next',0)
    monkeypatch.setattr(feed,'_last',None)
    monkeypatch.setattr(feed,'latest',latest)
    monkeypatch.setattr(wb,'save_evidence',save)
    monkeypatch.setattr(wb,'liangmai',SimpleNamespace(call=request,snapshot_eligible_at=lambda api:0,settings=SimpleNamespace(liangmai_snapshot_cooldown=60)))
    await asyncio.gather(feed.refresh(DAY),feed.refresh(DAY))
    assert len(calls)==len(saved)==1
    assert not saved[0]['ok'] and saved[0]['code']=='source_regressed'


@pytest.mark.parametrize('age,allowed',[(120,True),(121,False)])
def test_gate_still_uses_quote_time_not_time_fetched(age,allowed):
    rows=quotes(NOW-timedelta(seconds=age))
    ev={'market_snapshot_all':{'payload':rows,'status':'ready','fetched_at':NOW}}
    assert market_gate(ev,NOW)['allowed'] is allowed
    rows.pop()
    rows.append(rows[0])
    assert not market_gate(ev,NOW)['allowed']


def test_session_quality_counts_market_weak_as_valid_and_excludes_breaks():
    from app.services.execution_audit import session_quality
    def tick(t,**market):
        return {'asof':DAY+'T'+t+':00+08:00','market':market}
    morning,afternoon=session_quality([tick('09:36',data_issue=True),tick('11:30',data_issue=True),
        tick('13:01',allowed=False,data_issue=False),tick('14:50',data_issue=True),tick('15:00',data_issue=True)])
    assert (morning['rounds'],morning['rate'])==(1,100)
    assert (afternoon['rounds'],afternoon['rate'])==(2,50)


def test_wait_finishes_inside_one_session_never_at_lunch_close_or_weekend():
    near_break=NOW.replace(hour=11,minute=29,second=55)
    assert feed._wait_seconds(near_break,104,100)==4
    assert feed._wait_seconds(near_break,105,100) is None
    assert feed._wait_seconds(near_break,6000,100) is None
    assert feed._wait_seconds(NOW.replace(hour=12),0,100) is None
    assert feed._wait_seconds(NOW.replace(hour=14,minute=59,second=59),101,100) is None
    assert feed._wait_seconds(NOW+timedelta(days=1),0,100) is None


async def test_early_clock_arms_one_wait_and_respects_moved_deadline(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW
    clock=[100.0]
    sleeps=[]
    sends=[]
    async def sleep(delay):
        sleeps.append(delay)
        # Another caller consumes the permit meanwhile; re-check on wake.
        if len(sleeps)==1:
            assert feed._task is this_task
            feed.trigger(NOW)
            feed._next=160.0
        clock[0]+=delay
    async def calendar():return [DAY]
    async def refresh(day,*,scheduled):sends.append((day,clock[0],scheduled))
    monkeypatch.setattr(feed,'datetime',Clock)
    monkeypatch.setattr(feed,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    monkeypatch.setattr(feed,'asyncio',SimpleNamespace(sleep=sleep,create_task=asyncio.create_task))
    monkeypatch.setattr(feed,'_task',None)
    monkeypatch.setattr(feed,'_next',100.004)
    monkeypatch.setattr(feed,'stored_calendar',calendar)
    monkeypatch.setattr(feed,'refresh',refresh)
    feed.trigger(NOW)
    this_task=feed._task
    feed.trigger(NOW)
    assert this_task is feed._task
    await this_task
    assert sleeps==pytest.approx([0.004,59.996])
    assert sends==[(DAY,160.0,True)]
    async def holiday():return []
    monkeypatch.setattr(feed,'stored_calendar',holiday)
    feed.trigger(NOW)
    await feed._task
    assert len(sends)==1


async def test_failed_snapshot_honors_gateway_start_deadline_and_retry(monkeypatch):
    mono=[100.]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW
    requests=[]
    async def call(*args,**kwargs):
        requests.append(tuple(args))
        mono[0]=114
        return {'ok':False,'code':'60036','_meta':{'retryAfterSeconds':100}}
    async def save(*args):return {'status':'error'}
    monkeypatch.setattr(feed,'datetime',Clock)
    monkeypatch.setattr(feed,'time',SimpleNamespace(monotonic=lambda:mono[0]))
    monkeypatch.setattr(feed,'_last',None)
    monkeypatch.setattr(feed,'_next',0)
    monkeypatch.setattr(feed,'_lock',asyncio.Lock())
    monkeypatch.setattr(wb,'save_evidence',save)
    monkeypatch.setattr(wb,'liangmai',SimpleNamespace(call=call,
                        snapshot_eligible_at=lambda api:175.,settings=SimpleNamespace(liangmai_snapshot_cooldown=60)))
    await feed.refresh(DAY)
    assert feed._next==214
    mono[0]=213.99
    assert await feed.refresh(DAY)=={'status':'error'}
    assert len(requests)==1


@pytest.mark.parametrize('origin,retry,gateway,expected',[
    ('slot',60,162,162),           # slot actually granted 2s after request began
    ('provider',75,205,205),      # server Retry-After is relative to HTTP response
])
async def test_30_second_502_uses_slot_not_completion_for_local_cooldown(monkeypatch,origin,retry,gateway,expected):
    clock=[100.]
    async def call(*args,**kwargs):
        clock[0]=130.
        return {'ok':False,'code':'502','_meta':{
            'retryAfterSeconds':retry,'retryAfterSource':origin,'remoteCalls':1}}
    async def save(*args):return {'status':'error'}
    monkeypatch.setattr(feed,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    monkeypatch.setattr(feed,'_last',None)
    monkeypatch.setattr(feed,'_next',0)
    monkeypatch.setattr(feed,'_lock',asyncio.Lock())
    monkeypatch.setattr(wb,'save_evidence',save)
    monkeypatch.setattr(wb,'liangmai',SimpleNamespace(call=call,
                         snapshot_eligible_at=lambda api:gateway,settings=SimpleNamespace(liangmai_snapshot_cooldown=60)))
    await feed.refresh(DAY)
    assert feed._next==expected


@pytest.mark.parametrize('code,remote,age,recorded',[
    ('502',1,None,'502'), ('429',0,None,None), ('429',1,None,'429'),
    ('success',1,130,'source_stale'), ('success',1,95,'source_regressed'),
    ('deadline_exceeded',0,None,None), ('deadline_exceeded',1,None,'deadline_exceeded'),
])
async def test_ineffective_market_attempt_keeps_provenance_without_wait(monkeypatch,code,remote,age,recorded):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW
    attempted=NOW-timedelta(seconds=33)
    metadata={'remoteCalls':remote, 'providerAttemptedAt':attempted.isoformat() if remote else None}
    async def call(*args,**kwargs):
        if code=='success':
            return {'ok':True,'code':0,'data':quotes(NOW-timedelta(seconds=age)),'_meta':metadata}
        return {'ok':False,'code':code,'_meta':metadata}
    async def latest(day):return {'payload':quotes(NOW-timedelta(seconds=42))}
    async def save(*args):return {'status':'local'}
    async def retained(day):return {'status':'local'}
    # An unsent queue expiry now reads retained state instead of saving a receipt.
    monkeypatch.setattr(feed,'retained',retained)
    captured=[]
    monkeypatch.setattr(feed,'datetime',Clock)
    monkeypatch.setattr(feed,'_last',None)
    monkeypatch.setattr(feed,'_next',0)
    monkeypatch.setattr(feed,'_lock',asyncio.Lock())
    monkeypatch.setattr(feed,'latest',latest)
    monkeypatch.setattr(wb,'save_evidence',save)
    monkeypatch.setattr(feed.market_minute_store,'submit_upstream_gap',
                        lambda at,c,*,calendar_checked:captured.append((at,c,calendar_checked)))
    monkeypatch.setattr(wb,'liangmai',SimpleNamespace(call=call,snapshot_eligible_at=lambda api:0,
                        settings=SimpleNamespace(liangmai_snapshot_cooldown=60)))
    assert await feed.refresh(DAY,scheduled=True)=={'status':'local'}
    assert captured==([(attempted,recorded,True)] if recorded else [])


async def test_no_gap_for_trade_date_mismatch_or_off_hours(monkeypatch):
    sent=NOW.replace(hour=12)
    async def call(*args,**kwargs):
        return {'ok':False,'code':502,'_meta':{'remoteCalls':1,'providerAttemptedAt':sent.isoformat()}}
    async def save(*args):return {}
    seen=[]
    monkeypatch.setattr(feed.market_minute_store,'submit_upstream_gap',lambda *a,**k:seen.append(a))
    monkeypatch.setattr(feed,'_last',None)
    monkeypatch.setattr(feed,'_lock',asyncio.Lock())
    monkeypatch.setattr(wb,'save_evidence',save)
    monkeypatch.setattr(wb,'liangmai',SimpleNamespace(call=call,snapshot_eligible_at=lambda api:0,
                        settings=SimpleNamespace(liangmai_snapshot_cooldown=60)))
    await feed.refresh(DAY)
    sent=NOW+timedelta(days=1)
    await feed.refresh((NOW+timedelta(days=1)).date().isoformat())
    assert not seen


def test_future_quote_cannot_appear_live_even_if_coverage_claims_fresh():
    from app.services.data_evidence import freshness
    from app.services.market_feed import describe_status
    now=datetime.fromisoformat('2026-12-11T09:36:00+08:00')
    stamp='2026-12-11T09:37:01+08:00'
    assert freshness(stamp,'2026-12-11',now)['state']=='invalid'
    state=describe_status(dict(as_of=now.isoformat(),source_at=stamp,status='live',fresh_n=5587),{'failures':0})
    assert state['phase']=='stale' and state['fresh_n']==0 and state['error_code']=='source_future'
