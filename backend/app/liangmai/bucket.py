"""A capacity-one token bucket shared by gateway clients on the local host."""
import fcntl
import os
import sqlite3
import asyncio
from contextvars import ContextVar
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from time import time


history_lane = ContextVar('history_lane', default=None)
foreground_chart = ContextVar('foreground_chart', default=False)


class PrioritySlots:
    """Interactive reads get the next available permit before queued background work."""

    def __init__(self, capacity):
        self.slots = asyncio.Semaphore(capacity)
        self.changed = asyncio.Condition()
        self.interactive_waiters = 0

    @asynccontextmanager
    async def take(self, interactive):
        async with self.changed:
            if interactive:
                self.interactive_waiters += 1
            try:
                await self.changed.wait_for(lambda: not self.slots.locked()
                                            and (interactive or not self.interactive_waiters))
                await self.slots.acquire()
            finally:
                if interactive:
                    self.interactive_waiters -= 1
                self.changed.notify_all()
        try:
            yield
        finally:
            async with self.changed:
                self.slots.release()
                self.changed.notify_all()


def history_rate(at):
    hhmm = at.hour * 100 + at.minute
    if at.weekday() < 5 and 915 <= hhmm < 1535:
        return 60
    if at.weekday() < 5 and 1535 <= hhmm < 1845:
        return 140
    return 150


def _state_dir():
    return Path(os.environ.get('GUANMAI_STATE', Path.home()/'.local/share/guanmai/postgres'))


@contextmanager
def daily_history_window():
    """Mark the actual daily import, including gaps between its child batches."""
    path = _state_dir()/'daily-import.lock'
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with path.open('a') as fd:
        fcntl.flock(fd,fcntl.LOCK_SH)
        yield


def daily_history_active():
    path = _state_dir()/'daily-import.lock'
    try:
        with path.open('r') as fd:
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


class GatewaySlots:
    """Hold a real permit through HTTP completion. Crashed processes release file locks."""
    # Worker processes must all agree on these file numbers. A protected
    # caller can borrow 0..2, never a different caller's dedicated wire.
    _dedicated = {'intraday_panel': 3, 'watched_chart': 4, 'snapshot': 5}

    def __init__(self, root=None):
        self.root = root
        self.capacity = 6
        self._busy = set()
        self.local = PrioritySlots(self.capacity)
        self.background = asyncio.Semaphore(self.capacity-1)

        # Do not let chart, quote or calibration jobs occupy the last wire
        # permit for a full market sample, even with multiple worker processes.
        self.ordinary = PrioritySlots(self.capacity-1)
        self.reserve_background = asyncio.Semaphore(self.capacity-2)

    def _claim(self, interactive, reserve, lane):
        if callable(lane):
            # A visible chart can join a queued minute calibration.
            lane = lane()
        if lane is None:
            stop = self.capacity - int(reserve)
            slots = range(stop-1,-1,-1) if interactive else range(stop-1)
        else:
            # Isolate the standby worker from slow history downloads. Two
            # host-wide batch permits cannot borrow any of the original six.
            if lane=='rolling':
                slots = (6,7)
            elif lane=='calibration':
                # The two calibration workers must progress even if historical
                # jobs stall. AttemptBudget still charges every physical start.
                slots = (8,9)
            else:
                slots = (0,1,2) if lane=='shared' else (self._dedicated[lane],2,1,0)
        if self.root is not None:
            self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        for slot in slots:
            if slot in self._busy:
                continue
            fd = None
            if self.root is not None:
                fd = (self.root/str(slot)).open('a')
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    fd.close()
                    continue
                except OSError:
                    fd.close()
                    raise
            self._busy.add(slot)
            return slot,fd
        return None

    @asynccontextmanager
    async def take(self, interactive, *, reserve=False, lane=None):
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as held:
            # A process waiting on shared files must not pin the local permits
            # needed by the protected lanes. Legacy callers keep reserve=True.
            if lane is None:
                if not interactive:
                    semaphore = self.reserve_background if reserve else self.background
                    await held.enter_async_context(semaphore)
                if reserve:
                    await held.enter_async_context(self.ordinary.take(interactive))
                await held.enter_async_context(self.local.take(interactive))
            while (claim := self._claim(interactive,reserve,lane)) is None:
                await asyncio.sleep(.05)
            slot,fd=claim
            held.callback(self._busy.remove,slot)
            if fd is not None:
                held.enter_context(fd)
            yield


class TokenBucket:
    def __init__(self, path=None, clock=time):
        self.path = Path(path) if path is not None else None
        self.clock = clock
        self.next_token = self.blocked = self.history_next = 0.0
        self.urgent_waiters = 0

    @contextmanager
    def waiting(self, interactive):
        if not interactive:
            yield
            return
        self.urgent_waiters += 1
        try:
            if self.path is None:
                yield
            else:
                self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                with self.path.with_suffix('.priority').open('a') as fd:
                    fcntl.flock(fd,fcntl.LOCK_SH)
                    yield
        finally:
            self.urgent_waiters -= 1

    def _priority_wait(self):
        if self.urgent_waiters:
            return True
        if self.path is not None:
            try:
                with self.path.with_suffix('.priority').open('r') as fd:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except FileNotFoundError:
                pass
        return False

    def _update(self, interval, pause, history_interval):
        now = self.clock()
        # With a capacity of one, a token is either available or refilling until next_token.
        # An unused token cannot accumulate into a burst during lunch or after a restart.
        if pause:
            self.blocked = max(self.blocked, now + pause)
        if self.blocked > now:
            return 'cooldown', self.blocked - now
        next_allowed = max(self.next_token,self.history_next) if history_interval else self.next_token
        if next_allowed > now:
            return 'wait', next_allowed - now
        if history_interval:
            self.history_next = now + history_interval
        self.next_token = now + interval
        return 'granted', 0

    def update(self, interval, pause=0, history_interval=0, interactive=False):
        if not interactive and not pause and self._priority_wait():
            return 'wait', .05
        if self.path is None:
            return self._update(interval, pause, history_interval)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS budget (id INTEGER PRIMARY KEY, next_token REAL, blocked REAL)")
            row = db.execute("SELECT next_token,blocked FROM budget WHERE id=1").fetchone()
            self.next_token, self.blocked = row or (0, 0)
            if history_interval:
                row = db.execute('SELECT next_token FROM budget WHERE id=2').fetchone()
                self.history_next = row[0] if row else 0
            decision = self._update(interval, pause, history_interval)
            if history_interval and decision[0] == "granted":
                db.execute("INSERT OR REPLACE INTO budget VALUES(2,?,0)", (self.history_next,))
            db.execute("INSERT OR REPLACE INTO budget VALUES(1,?,?)", (self.next_token, self.blocked))
        return decision
