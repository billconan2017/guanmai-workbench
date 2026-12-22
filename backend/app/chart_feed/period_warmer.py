"""Background period prefetch shares the chart-period cache and gateway with chart requests."""
import asyncio
import logging
from datetime import date
from time import monotonic

from sqlalchemy import text

from app.database import engine

WATCH_PERIODS = ('5m', '1h', '4h', 'five')
LIVE_PERIODS = ('5m', 'five')
logger = logging.getLogger(__name__)


async def warm_universe(day, previous):
    """Current holdings and candidates actually registered for this trading day."""
    async with engine.connect() as db:
        positions = (await db.execute(text("SELECT state->'positions' FROM wb_sim_account WHERE id=1"))).scalar() or []
        signals = (await db.execute(text(
            "SELECT DISTINCT code FROM wb_paper_signals WHERE trade_date=:day ORDER BY code"
        ), {'day': day})).scalars().all()
    held = [p['code'] for p in positions if p.get('code') and not p.get('closed_at') and (p.get('shares') or 0) > 0]
    return held, signals


async def fetch_period(code, day, period):
    from .period_cache import resolve_period
    return await resolve_period(code, day, period, 'n', local_only=True)


async def fetch_watch(code, day, period):
    from .period_cache import resolve_period
    return await resolve_period(code, day, period, 'n', prefetch=True)


class PeriodWarmer:
    """Startup and timer reads stay local. Only an accepted watch may initiate a fill."""
    def __init__(self, fetch=fetch_period, universe=warm_universe, watch_fetch=None):
        self.fetch = fetch
        self.watch_fetch = watch_fetch or (fetch_watch if fetch is fetch_period else fetch)
        self.active_until = 0
        self.universe = universe
        self.pending = {}
        self.active = set()
        self.workers = set()
        self.poll_task = None
        self.startup_done = False

    def enqueue(self, code, day, periods, priority):
        if not isinstance(code, str) or not (len(code) == 6 and code.isascii() and code.isdigit()):
            return
        if priority == 0:
            self.active_until = monotonic() + 60
        for period in periods:
            key = (code, day, period)
            if key not in self.active:
                self.pending[key] = min(priority, self.pending.get(key, priority))
        target = min(2, len(self.active) + len(self.pending))
        self.workers.difference_update(t for t in tuple(self.workers) if t.done())
        while len(self.workers) < target:
            task = asyncio.create_task(self._drain())
            self.workers.add(task)
            task.add_done_callback(self.workers.discard)

    async def _drain(self):
        while self.pending:
            key = min(self.pending, key=self.pending.get)
            priority = self.pending.pop(key)
            self.active.add(key)
            try:
                read = self.watch_fetch if priority == 0 else self.fetch
                await read(*key)
            except Exception as exc:
                logger.warning('周期预热未完成 %s/%s/%s (%s)', *key, type(exc).__name__)
            finally:
                self.active.discard(key)

    async def poll(self, now, calendar):
        self.poll_task = asyncio.current_task()
        try:
            today = now.date().isoformat()
            hm = now.strftime('%H:%M')
            # Don't persist an empty current session on a pre-open restart.
            days = sorted({d for d in calendar if date.fromisoformat(d).weekday() < 5
                           and d <= today and (d < today or hm >= '09:30')})
            if not days:
                return
            live = today == days[-1] and ('09:30' <= hm < '11:35' or '13:00' <= hm < '15:05')
            if self.startup_done and (not live or monotonic() >= self.active_until):
                return
            previous = max((d for d in days if d < today), default=None)
            held, observed = await self.universe(today, previous)
            if not self.startup_done:
                for day in reversed(days[-3:]):
                    for code in held:
                        self.enqueue(code, day, WATCH_PERIODS, priority=1)
                self.startup_done = True
            if live:
                for code in (*held, *observed):
                    self.enqueue(code, today, LIVE_PERIODS, priority=1)
        finally:
            self.poll_task = None

    async def close(self):
        tasks = [t for t in (*self.workers, self.poll_task) if t and t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
        self.workers.clear()
        self.startup_done = False
