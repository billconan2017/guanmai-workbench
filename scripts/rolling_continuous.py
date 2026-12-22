"""Metered chart fallback for uncovered symbols. No market receipt, strategy or account writes."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import timedelta
import fcntl
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'backend'), str(ROOT)]
if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.getenv('GUANMAI_CONFIG',Path.home()/'.config/guanmai/runtime.env')))
    if os.getenv('GUANMAI_STATE'):
        os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))

from scripts import rolling_quotes as base, rolling_fallback
from scripts.rolling_evidence import Tape
from scripts.rolling_coverage import Coverage, POLL_SECONDS
from app.liangmai.sampling_window import safe_transport_code
from app.liangmai.parsing import number
from app.liangmai.attempt_budget import ROLLING_LIMIT
from app.services.market_session import session_state
from app.services import disclosure_guard

INTERVAL = 1.0
MIN_SPACING = .5
IN_FLIGHT = 2


def publish(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False))
    tmp.replace(path)


def eligible(day, sessions, at):
    return (at.date().isoformat()==day and bool(base.sampling_window(at))
            and session_state(day, sessions)['state']=='open')


class AbortBeforeWire(Exception):
    """The session closed or a concurrent reply requested a pause while queued."""


class Continuous(base.Run):
    """Spread starts over the minute even if a gateway slot was slow to clear."""
    def __init__(self, day, roster, pool, root, tape):
        super().__init__(day,roster,pool,root)
        self.tape = tape
        self.cursor = root/'rolling_continuous_cursor.json'
        self.offset, self.last_start, self.latest, self.last_ref = tape.restore()
        # A stable rotation only supplies the residual gaps after held/decision names.
        self.plan = base.batch_plan(day,roster,[],self.offset)
        self.next_wire = self.pause = 0.
        self.spacing = INTERVAL
        self.started_at = base.now()
        self.sent.extend(t for t in tape.recent_starts(ROLLING_LIMIT)
                         if t > self.started_at-timedelta(seconds=60))
        self.next_pool = self.started_at+timedelta(minutes=5)
        self.misses = self.denied = 0
        self.last_codes = []
        self.ref_task = None
        self.coverage = Coverage(roster)
        self.attempted = {}
        self.next_check = 0.
        self.reserve_skips = 0

    async def check_coverage(self, at):
        if time.monotonic() < self.next_check:
            return
        previous = self.coverage.stats['mode']
        try:
            async with asyncio.timeout(2):
                await self.coverage.refresh(base.engine, at)
        except Exception as exc:
            # Cannot prove a data gap. Do not turn a local DB incident into vendor traffic.
            self.coverage.error = type(exc).__name__
        warnings = await asyncio.to_thread(disclosure_guard.screening, self.day, at)
        self.coverage.halted = {r['code'] for r in warnings['items']
                                if r.get('halt_day') == self.day}
        self.coverage.decide(at, self.pool)
        self.next_check = time.monotonic()+POLL_SECONDS
        if previous != self.coverage.stats['mode']:
            print('rolling admission',json.dumps(self.coverage.stats),flush=True)

    def report(self, active):
        super().report(active,admission=dict(self.coverage.stats, reserve_skips=self.reserve_skips,
                                            denied=self.denied))

    def running(self, at):
        return not self.halt and at.date().isoformat()==self.day and bool(base.sampling_window(at))

    def wait(self, at):
        # Both the rolling 60 s window (including restarts) and the shared
        # wall-minute budget apply. A late response never queues a burst.
        remaining = self.spacing-(at-self.last_start).total_seconds() if self.last_start else 0.
        window = 60-(at-self.sent[-ROLLING_LIMIT]).total_seconds() if len(self.sent)>=ROLLING_LIMIT else 0.
        return max(0., remaining, window, max(self.pause,self.next_wire)-time.monotonic())

    async def fetch(self, codes, released):
        batch = None

        def started():
            nonlocal batch
            stamp = base.now()
            if batch is not None:
                raise RuntimeError('unexpected gateway retry')
            if not self.running(stamp) or self.wait(stamp)>0:
                raise AbortBeforeWire
            wire = time.monotonic()
            batch = self.tape.begin(self.offset,stamp,codes)
            self.attempted.update(dict.fromkeys(codes,stamp))
            self.offset += 1
            self.started += 1
            self.sent.append(stamp)
            self.last_start = stamp
            # Stay on the original 1 s cadence. Only repay up to half a
            # second of quota/transport jitter; reset after long stalls.
            drift = round(wire-self.next_wire,6)
            self.spacing = (INTERVAL if not self.next_wire or drift>=INTERVAL
                            else max(INTERVAL-drift,MIN_SPACING))
            self.next_wire = wire+self.spacing
            released.set()

        try:
            at = base.now()
            if not self.running(at):
                return
            seconds = min(12.,(base.sampling_window(at).start_before-at).total_seconds())
            try:
                async with asyncio.timeout(seconds):
                    reply = await base.liangmai.chart_request(base.API,dict(stock_codes=','.join(codes)),
                            on_attempt=started,timeout=9,priority='rolling')
            except AbortBeforeWire:
                return
            except TimeoutError:
                reply = dict(ok=False,code='wire_timeout' if batch else 'queue_timeout')
            seen = base.now()
            error = str(reply.get('code'))
            if error in ('401','403','token_missing','not_connected','422','invalid_request'):
                self.halt = True
            if batch is None:
                # Local reserve refusal is not a remote attempt. Keep the same slice.
                self.denied += 1
                delay = number((reply.get('_meta') or {}).get('retryAfterSeconds')) or 1
                self.pause = max(self.pause,time.monotonic()+max(1,delay))
                return
            payload = reply.get('data') if reply.get('ok') else None
            valid = base.verified(payload,codes,seen) if base.sampling_window(seen) else []
            reason = ('ok' if len(valid)==len(codes) else 'partial') if reply.get('ok') else (
                'wire_timeout' if error=='wire_timeout' else safe_transport_code(error) or 'other')
            self.tape.finish(batch,seen,payload,valid,reason,base.now)
            self.received += len(valid)
            self.misses = 0 if valid else self.misses+1
            self.last_codes = [c for c in codes if c not in {v['code'] for v in valid}]
            if len(valid)!=len(codes):
                (self.partial if valid else self.failed).append(seen)
                self.bad += 1
                self.failures[reason] += 1
            for row in valid:
                code,t = row['code'],row['stamp']
                self.latest[code] = max(t,self.latest.get(code,t))
            if error in ('429','60036'):
                delay = number((reply.get('_meta') or {}).get('retryAfterSeconds')) or 30
                self.pause = max(self.pause,time.monotonic()+max(5,delay))
            elif self.misses>=3:
                self.pause = max(self.pause,time.monotonic()+min(60,5*self.misses))
            # Chart-only observations. Neither the market gate nor native candles consume them.
            if valid and (self.coverage.limit or base.outage(base.liangmai.snapshot_circuit.status())):
                try:
                    async with asyncio.timeout(3):
                        await base.viewed_quote.archive(valid)
                except Exception as exc:
                    print('chart archive:',type(exc).__name__,flush=True)
        finally:
            released.set()

    async def reference(self, at, codes):
        receipt = await asyncio.to_thread(rolling_fallback.sample,codes,at)
        self.tape.reference(at,receipt)
        publish(self.file.with_name('rolling_fallback.json'),dict(at=at.isoformat(),**receipt))
        print('fuyao',at.isoformat(),receipt['status'],receipt['reason'],len(receipt['items']),flush=True)

    def maybe_reference(self, at):
        if self.ref_task and not self.ref_task.done():
            return
        if self.ref_task:
            self.ref_task.result()
            self.ref_task = None
        if self.last_ref and (at-self.last_ref).total_seconds()<60:
            return
        if self.misses<2:
            if (at-self.started_at).total_seconds()<70:
                return
            fresh = sum(0 <= (at-t).total_seconds() <= 120 for t in self.latest.values())
            if fresh>=1000:
                return
        missing = [c for c in self.pool if c not in self.latest or (at-self.latest[c]).total_seconds()>120]
        codes = [c for c in dict.fromkeys(missing+self.last_codes)
                 if c not in self.coverage.covered][:base.SIZE]
        if codes:
            self.last_ref = at
            self.ref_task = asyncio.create_task(self.reference(at,codes))

    async def collect(self):
        inflight = set()
        report_after = 0.
        retry = None
        try:
            while self.running(at:=base.now()):
                for task in tuple(inflight):
                    if task.done():
                        inflight.remove(task)
                        task.result()
                await self.check_coverage(at)
                if time.monotonic()>=report_after:
                    self.report(True)
                    if self.coverage.limit:
                        self.maybe_reference(at)
                    report_after = time.monotonic()+3
                if at>=self.next_pool:
                    self.next_pool = at+timedelta(minutes=5)
                    try:
                        async with asyncio.timeout(3):
                            _,self.pool = await base.scope(self.day)
                    except Exception as exc:
                        print('focus refresh:',type(exc).__name__,flush=True)
                if not self.coverage.due(base.now(),self.sent,self.last_start):
                    await asyncio.sleep(1)
                    continue
                if (delay:=self.wait(base.now()))>0:
                    await asyncio.sleep(min(1.,delay))
                    continue
                if len(inflight)>=IN_FLIGHT:
                    await asyncio.wait(inflight,timeout=1,return_when=asyncio.FIRST_COMPLETED)
                    continue
                # AttemptBudget rechecks the host-wide reserve atomically at the wire.
                available = await asyncio.to_thread(base.liangmai._attempt_budget.capacity,base.now())
                if (available['available']<=base.ROLLING_RESERVE
                        or available['total_used']>=base.liangmai._attempt_budget.safe_rate):
                    self.reserve_skips += 1
                    await asyncio.sleep(1)
                    continue
                codes = [c for c in retry or [] if c not in self.coverage.covered and
                         c not in self.coverage.halted and
                         (self.coverage.stats['mode']=='market_gap' or c in self.pool)]
                if not codes:
                    codes = self.coverage.targets(base.now(), self.pool, self.plan, self.attempted, base.SIZE)
                if not codes:
                    await asyncio.sleep(1)
                    continue
                released = asyncio.Event()
                before = self.offset
                task = asyncio.create_task(self.fetch(codes,released))
                inflight.add(task)
                await released.wait()
                retry = codes if before==self.offset else None
        finally:
            if self.ref_task:
                inflight.add(self.ref_task)
            results = await asyncio.gather(*inflight,return_exceptions=True)
            self.report(False)
            for result in results:
                if isinstance(result,Exception):
                    raise result


async def main():
    at = base.now()
    day = at.date().isoformat()
    if not base.sampling_window(at):
        print('outside_session',day)
        return
    root = Path(os.getenv('GUANMAI_HEALTH_ROOT',Path.home()/'.local/share/guanmai/health'))
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (root/'rolling_quotes.lock').open('a') as lease:
        try:
            fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            if not eligible(day,await base.stored_calendar(),base.now()):
                print('calendar_not_open',day)
                return
            roster,pool = await base.scope(day)
            if base.liangmai._attempt_budget.path is None:
                raise RuntimeError('shared meter required')
            await base.liangmai.connect()
            with closing(Tape(day)) as tape:
                await Continuous(day,roster,pool,root,tape).collect()
        finally:
            await base.liangmai.close()
            await base.engine.dispose()


if __name__=='__main__':
    try:
        asyncio.run(main())
    except Exception as exc:
        print('rolling failed',type(exc).__name__,file=sys.stderr)
        sys.exit(1)
