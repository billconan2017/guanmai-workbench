"""Durable, date-scoped work for the market panels, dispatched by the chart scheduler."""
import asyncio
import json
import logging
import math
from datetime import datetime
from pathlib import Path

from app.services.data_evidence import SH
from app.services.market_panels import RELEASE_TIMES
from app.services.market_session import session_state
from .models import check_day
from . import panel_windows as windows
from .period_store import _replacement

logger = logging.getLogger(__name__)
COOLDOWN = 300
MAX_BACKOFF = 3600
WORKERS = 2

def auction_release(day):
    # The 09:25 closing cross is normally published in the 09:26 collection.
    return datetime.fromisoformat(day+'T09:26:15').replace(tzinfo=SH)

# auction-review joins the close archive so the tail (period 1) rankings, which
# are published at 15:10, are collected in the same daily pass.
# intraday-monitor joins for the same-day final boards only; its latest-only
# APIs can never reconstruct a prior session (guarded in snapshot_jobs._work).
DAILY = ('capital-flow', 'mood-snapshot', 'lhb-daily', 'auction-review', 'intraday-monitor')
ON_DEMAND = ('lhb-daily', 'auction-review', 'mood-snapshot')


def job_paths(job_root, name, day, daily):
    if name not in (DAILY if daily else ON_DEMAND):
        raise ValueError('该面板不能按此方式补采')
    check_day(day)
    key = f'{day}.{name}.{"close" if daily else "fill"}'
    return job_root / 'pending' / key, job_root / 'state' / (key + '.json')


def archive_status(archive_root, name, day):
    """Observe the close job without creating a marker or waking the scheduler."""
    if name not in DAILY:
        return None
    marker, path = job_paths(Path(archive_root) / '_jobs',name,day,True)
    try:
        record = json.loads(path.read_text())
        return {key:record[key] for key in ('state','attempts','checked_at','next_at','last_error') if key in record}
    except FileNotFoundError:
        return {'state':'queued','attempts':0} if marker.is_file() else None
    except (OSError, ValueError):
        return {'state':'unknown','last_error':'收盘归档状态暂不可读'}


class SnapshotJobs:
    def __init__(self, root, collect, clock=None, wake=None, retryable=None):
        self.root = Path(root) / '_jobs'
        self.collect = collect
        self.wake = wake
        self.retryable = retryable
        self.clock = clock or (lambda: datetime.now(SH))
        self.active = {}
        self.archive_checked_on = None
        self.auction_checked_on = None
        self.auction_calendar_retry = 0
        self.next_calendar_check = 0

    def _paths(self, name, day, daily):
        return job_paths(self.root,name,day,daily)

    @staticmethod
    def _read(path):
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            return {}

    @staticmethod
    def _save(path, state):
        path.parent.mkdir(parents=True, exist_ok=True)
        with _replacement(path) as stream:
            stream.write(json.dumps(state, ensure_ascii=False).encode())

    def request(self, name, day, *, daily=False):
        """Only create a small local marker. The scheduler owns all upstream requests."""
        pending, path = self._paths(name, day, daily)
        old = self._read(path)
        clock=self.clock()
        now=clock.timestamp()
        if name=='auction-review' and day==clock.date().isoformat():
            release=auction_release(day)
            if clock<release:
                return {'state':'waiting_auction','retry_after':math.ceil((release-clock).total_seconds()),
                        'attempts':0,'reason':'等待09:26竞价结果落盘'}
            checked=old.get('checked_at')
            if checked and datetime.fromisoformat(checked)<release:
                old={'state':'queued','attempts':0,'next_at':now,'checked_at':clock.isoformat(),
                     'premarket_attempts':old.get('attempts',0)}
                self._save(path,old)
        wait = max(0, math.ceil(old.get('next_at', 0) - now))
        state = old.get('state', 'queued')
        observed = {'state':state, 'retry_after':wait, 'attempts':old.get('attempts', 0),
                    'last_error':old.get('last_error'), 'reason':old.get('last_error')}
        if state == 'unavailable':
            return {**observed, 'retry_after':0}
        if state == 'ready':
            if daily or (wait and (self.root.parent/day/(name+'.parquet')).is_file()):
                return observed
            # A deleted partition needs rebuilding even after a previous success.
            # The old next_at survives the new marker so cooldown still applies.
            observed.update(state='queued')
        pending.parent.mkdir(parents=True, exist_ok=True)
        try:
            pending.touch(exist_ok=False)
        except FileExistsError:
            pass
        else:
            if not wait and not daily and self.wake is not None:
                self.wake()
        return observed

    async def schedule_auction(self,calendar):
        now=self.clock()
        day=now.date().isoformat()
        if (now.weekday()>=5 or now<auction_release(day) or self.auction_checked_on==day
                or now.timestamp()<self.auction_calendar_retry):
            return
        self.auction_calendar_retry=now.timestamp()+60
        state=session_state(day,await calendar())['state']
        if state=='unknown':
            return
        if state=='open':
            await asyncio.to_thread(self.request,'auction-review',day)
        self.auction_checked_on=day

    async def run_intraday(self,name,calendar):
        at=self.clock()
        slot=windows.scheduled_slot(name,at)
        day=at.date().isoformat()
        retry=False
        if not slot and not windows.opening(at):
            # Transient transport failures and legacy 429 receipts earn a paced
            # retry between slots; an explicit retryable() veto (circuit/provider
            # cooldown still binding) keeps the retry from burning denied calls.
            current=await asyncio.to_thread(windows.read_latest,self.root.parent,day)
            entry=current.get(name,{})
            slot=windows.retry_slot(name,at,entry)
            if not slot:
                return
            if self.retryable is not None:
                ready=await asyncio.to_thread(self.retryable,name,entry,at)
                if not ready:
                    return
            retry=True
        else:
            current=await asyncio.to_thread(windows.read_latest,self.root.parent,day)
            entry=current.get(name,{})
        if session_state(day,await calendar())['state']!='open':
            return
        prior=entry.get('attempt_at')
        if slot is None:
            # Opening-window rounds have no fixed slot; the minute is the round.
            # Pace one round per minute so the budget rotation advances without
            # double-firing, and never compare a datetime against None (the
            # 2026-12-11 09:31->09:32 TypeError that dropped opening retries).
            slot=at.replace(second=0,microsecond=0)
        if prior and datetime.fromisoformat(prior)>=slot:
            return
        # 80 mood rounds × four APIs + 48 flow rounds × seven + 24 monitor rounds × six
        # = 800 possible attempts/day. All use the existing background gateway slots
        # and the metered 120/minute safe budget.
        logger.info('盘中面板触发 %s %s',name,at.isoformat())
        try:
            result=await self.collect(name,day,intraday=True,retry=retry)
            logger.info('盘中面板结果 %s %s %s',name,at.isoformat(),result['status'])
        except Exception as exc:
            fields=dict(attempt_at=at.isoformat(),status='partial' if current.get(name,{}).get('at') else 'missing',
                        errors={name:'盘中采集失败 ('+type(exc).__name__+')'})
            await asyncio.to_thread(windows.update_latest,self.root.parent,day,name,fields)
            logger.warning('盘中面板失败 %s %s %s',name,at.isoformat(),type(exc).__name__)

    async def schedule_close(self, calendar):
        now = self.clock()
        day = now.date().isoformat()
        if (now.weekday() >= 5 or now.strftime('%H:%M') < '15:35' or self.archive_checked_on == day
                or now.timestamp() < self.next_calendar_check):
            return
        self.next_calendar_check = now.timestamp() + COOLDOWN
        state = session_state(day, await calendar())['state']
        if state == 'unknown':
            return
        if state == 'open':
            for name in DAILY:
                await asyncio.to_thread(self.request, name, day, daily=True)
        self.archive_checked_on = day

    def _due(self):
        now = self.clock().timestamp()
        eligible = []
        clock=self.clock()
        for marker in (self.root / 'pending').glob('*'):
            day, name, kind = marker.name.split('.')
            daily = kind == 'close'
            if name=='auction-review' and day==clock.date().isoformat() and now<auction_release(day).timestamp():
                continue
            # Upstream publishes these panels only after their official clock.
            release=RELEASE_TIMES.get(name)
            if release and day==clock.date().isoformat() and clock.strftime('%H:%M')<release:
                continue
            _, statefile = self._paths(name, day, daily)
            state = self._read(statefile)
            if state.get('state') == 'unavailable' or (daily and state.get('state') == 'ready'):
                marker.unlink(missing_ok=True)
                continue
            if state.get('next_at', 0) <= now:
                eligible.append((not daily, state.get('next_at', 0), day, name, daily))
        return sorted(eligible)

    async def _work(self, name, day, daily):
        marker, path = self._paths(name, day, daily)
        now = self.clock()
        if daily and day != now.date().isoformat():
            # These latest-only APIs cannot reconstruct yesterday after a restart.
            await asyncio.to_thread(self._save, path, {'state':'unavailable', 'last_error':'当日归档窗口已过'})
            marker.unlink(missing_ok=True)
            return
        old = await asyncio.to_thread(self._read, path)
        attempts = old.get('attempts', 0) + 1 if old.get('state') in ('retrying', 'running') else 1
        current = {'attempts':attempts, 'checked_at':now.isoformat(), 'next_at':now.timestamp()+COOLDOWN,
                   'state':'running'}
        # The recovery timestamp also prevents a crash or TERM from immediately repeating a pull.
        await asyncio.to_thread(self._save, path, current)
        try:
            result = await self.collect(name, day, daily=daily)
            retry = result.get('retryable', result['status'] == 'missing')
            success = result['status'] in ('ready', 'partial')
            reason = result.get('reason') or ('该交易日的部分来源暂时不可用' if retry else None)
        except Exception as exc:
            retry, success, reason = True, False, '后台补采失败 (' + type(exc).__name__ + ')'
            logger.warning('行情补采暂未完成 %s/%s (%s)', day, name, type(exc).__name__)
        delay = min(MAX_BACKOFF, COOLDOWN * 2**min(attempts-1, 4)) if retry else COOLDOWN
        finished = self.clock()
        current.update(state='retrying' if retry else ('ready' if success else 'unavailable'),
                       last_error=reason, checked_at=finished.isoformat(), next_at=finished.timestamp()+delay)
        await asyncio.to_thread(self._save, path, current)
        if not retry:
            marker.unlink(missing_ok=True)

    def _finished(self, key, task):
        self.active.pop(key, None)
        if not task.cancelled() and task.exception():
            logger.error('行情归档队列读写异常 %s/%s (%s)', *key, type(task.exception()).__name__)

    async def drain(self):
        if len(self.active) >= WORKERS:
            return
        for _, _, day, name, daily in await asyncio.to_thread(self._due):
            key = (day, name)
            if key in self.active:
                continue
            task = asyncio.create_task(self._work(name, day, daily))
            self.active[key] = task
            task.add_done_callback(lambda t,k=key:self._finished(k,t))
            if len(self.active) == WORKERS:
                break

    async def stop(self):
        tasks = list(self.active.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.active.clear()


def default_jobs(wake=None):
    # Delayed import keeps the read-path and dispatcher independently testable.
    from .market_snapshots import SnapshotStore, collect_panel, panel_retry_ready
    return SnapshotJobs(SnapshotStore().root, collect_panel, wake=wake, retryable=panel_retry_ready)


def enqueue(name, day):
    from .collector import instance
    return instance().snapshot_jobs.request(name, day)
