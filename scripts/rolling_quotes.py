"""Backup for individual charts during a full-market outage.

Uses the normal gateway's host-wide meter. Only the existing quote observation
table is written. No path here can publish a market receipt or unlock a trade.
"""
import argparse
import asyncio
from collections import Counter, deque
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'backend'), str(ROOT)]
if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.environ.get('GUANMAI_CONFIG',Path.home()/'.config/guanmai/runtime.env')))
    if os.getenv('GUANMAI_STATE'):
        os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))

from sqlalchemy import text
from app.database import engine
from app.liangmai.client import liangmai
from app.liangmai.parsing import number, records
from app.liangmai.attempt_budget import ROLLING_RESERVE
from app.liangmai.sampling_window import sampling_window
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar
from app.services import viewed_quote
from scripts.backfill_local_history import dated_directory

API = 'market_quote_multi'
SIZE = 20
# Rolling workers use their own two wire slots and the SAME host token bucket.


def now():
    return datetime.now(SH)


def outage(state):
    if str(state.get('error_code')) in {
            '401','403','429','60036','circuit_state_unavailable','rate_limiter_unavailable'}:
        return False
    # A slow primary + standby can consume a full minute. When the previous
    # tape is already stale, cover charts while the next round is pending.
    # Do not change the full-market breaker's thresholds or its retry clock.
    stamp=quote_time(state.get('last_source_at'))
    return state['failures']>=2 or (state['failures']==1 and stamp is not None
                                    and (now()-stamp).total_seconds()>120)


def verified(payload, codes, at):
    """Never infer identity by position, re-date a stale tick or fill a zero."""
    rows = records(payload)
    def identity(row):
        return str(row.get('dm') or row.get('code') or '').split('.')[0]
    counts = Counter(identity(r) for r in rows)
    accepted = []
    for row in rows:
        code = identity(row)
        if code not in codes or counts[code]!=1:
            continue
        market = 'SH' if code.startswith('6') else 'SZ' if code.startswith(('0','3')) else 'BJ'
        if any(str(row[k]).upper() not in (code,code+'.'+market)
               for k in ('code','dm','ts_code','full_code','symbol') if row.get(k) is not None):
            continue
        q = viewed_quote.normalized({**row,'code':code},at,code)
        change = number(row.get('pc'))
        if (not q or (number(row.get('v')) or 0)<=0 or change is None
                or abs(q['pct']-change)>.05):
            continue
        t = quote_time(q['quote_at'])
        if not sampling_window(t) or not viewed_quote.timely_stamp(t,at):
            continue
        accepted.append(dict(**q,day=at.date(),seen=at,stamp=t,code=code))
    return accepted


def batch_plan(day, roster, pool, offset=0):
    # Distribute markets and sectors throughout the rotation. One focus batch
    # every 8 ordinary batches, without turning that biased sample into breadth.
    ordered = sorted(roster, key=lambda c:hashlib.sha256((day+c).encode()).digest())
    focus = list(dict.fromkeys(c for c in pool if c in roster))
    priority_set=set(focus)
    main = [c for c in ordered if c not in priority_set]
    def chunks(codes):
        return [codes[i:i+SIZE] for i in range(0,len(codes),SIZE)]
    priority, ordinary = chunks(focus), chunks(main)
    i = j = 0
    while priority or ordinary:
        if priority and (not ordinary or i%8==0):
            yield priority[j%len(priority)]
            j+=1
        if ordinary:
            yield ordinary[(i+offset)%len(ordinary)]
            i+=1


async def scope(day):
    actual, roster = await dated_directory(day)
    if str(actual)!=day or not roster:
        raise ValueError('名册日期不匹配')
    async with engine.connect() as conn:
        held = (await conn.execute(text("""SELECT p->>'code' FROM wb_sim_account,
            LATERAL jsonb_array_elements(state->'positions') p
            WHERE id=1 AND coalesce(p->>'closed_at','')=''"""))).scalars().all()
        selected = (await conn.execute(text("""SELECT DISTINCT code FROM wb_paper_signals
            WHERE trade_date=:day ORDER BY code"""),{'day':day})).scalars().all()
    return roster,list(dict.fromkeys(c for c in held+selected if c in roster))


class Run:
    def __init__(self, day, roster, pool, root, *, pilot=0):
        self.day, self.roster, self.pool = day, roster, pool
        self.file = root/('rolling_pilot.json' if pilot else 'rolling_quotes.json')
        self.pilot = pilot
        self.stop_at = time.monotonic()+90 if pilot else float('inf')
        self.failures=Counter()
        self.sent, self.failed, self.partial = deque(), deque(), deque()
        self.latest = {}
        self.offset = 0
        self.cursor=root/'rolling_cursor.json'
        if not pilot and self.cursor.is_file():
            try:
                data=json.loads(self.cursor.read_bytes())
                if data['day']==day:
                    self.offset=max(0,int(data['offset']))
                    self.latest={c:t for c,v in data['seen'].items() if c in roster
                                 and (t:=quote_time(v)) and t.date().isoformat()==day and t<=now()}
            except (ValueError, KeyError, AttributeError, TypeError, OSError):
                self.offset=0
        self.plan=batch_plan(day,roster,pool,self.offset)
        self.received = self.started = self.bad = 0
        self.pause = 0
        self.last_report = None
        self.halt = False

    def report(self, active, *, admission=None):
        at=now()
        for q in (self.sent,self.failed,self.partial):
            while q and q[0] <= at-timedelta(seconds=60):
                q.popleft()
        fresh = {c:t for c,t in self.latest.items() if 0 <= (at-t).total_seconds() <= 120}
        summary = dict(at=at.isoformat(),active=active,source=API,
            universe_n=len(self.roster),pool_n=len(self.pool),fresh_n=len(fresh),
            same_minute_n=sum(t.replace(second=0,microsecond=0)==at.replace(second=0,microsecond=0)
                              for t in fresh.values()),
            calls_60s=len(self.sent),failed_60s=len(self.failed),partial_60s=len(self.partial),
            received_today=len(self.latest),
            calls=self.started,returned_valid=self.received,partial_or_failed=self.bad,breakdown=self.failures)
        if admission is not None:
            summary['admission']=admission
        temp=self.file.with_suffix('.tmp')
        temp.write_text(json.dumps(summary))
        temp.replace(self.file)
        if not active or self.last_report != at.minute:
            if not self.pilot:
                temp=self.cursor.with_suffix('.tmp')
                temp.write_text(json.dumps(dict(day=self.day,offset=self.offset,
                    seen={c:t.isoformat() for c,t in self.latest.items()})))
                temp.replace(self.cursor)
            self.last_report=at.minute
            print(json.dumps(summary),flush=True)

    def running(self,at):
        return (not self.halt and time.monotonic()<self.stop_at and at.date().isoformat()==self.day and sampling_window(at)
                and (self.started < self.pilot if self.pilot else outage(liangmai.snapshot_circuit.status())))

    async def worker(self):
        bad_run=0
        while self.running(now()):
            if (delay:=self.pause-time.monotonic())>0:
                await asyncio.sleep(min(2,delay))
                continue
            available=await asyncio.to_thread(liangmai._attempt_budget.capacity,now())
            if available['available']<=ROLLING_RESERVE:
                await asyncio.sleep(1)
                continue
            at=now()
            if not self.running(at):
                break
            window=sampling_window(at)
            seconds=min(12,(window.start_before-at).total_seconds(),self.stop_at-time.monotonic())
            if seconds<=.1:
                break
            codes=next(self.plan)
            if codes[0] not in self.pool:
                self.offset+=1
            sent=False
            def started():
                nonlocal sent
                sent=True
                self.sent.append(now())
                self.started+=1
            try:
                # Cancellation includes the wire queue. One physical send,
                # no internal retries or cache hits counted as fresh data.
                async with asyncio.timeout(seconds):
                    reply=await liangmai.chart_request(API,dict(stock_codes=','.join(codes)),
                        on_attempt=started,timeout=9,priority='rolling')
            except TimeoutError:
                reply=dict(ok=False,code='wire_timeout' if sent else 'queue_timeout')
            seen=now()
            if seen.date().isoformat()!=self.day or not sampling_window(seen):
                return
            error=str(reply.get('code'))
            if error in ('401','403','token_missing','not_connected','422'):
                self.halt=True
            if error in ('429','60036'):
                wait=float((reply.get('_meta') or {}).get('retryAfterSeconds') or 30)
                self.pause=max(self.pause,time.monotonic()+max(5,wait))
            rows=verified(reply.get('data'),codes,seen) if reply.get('ok') else []
            if len(rows)!=len(codes):
                (self.partial if rows else self.failed).append(seen)
                self.bad+=1
                reason='incomplete' if reply.get('ok') else error
                self.failures[reason if reason in ('queue_timeout','wire_timeout','network_error',
                    'incomplete','429','60036','500','502','503','504') else 'other']+=1
            if rows:
                await viewed_quote.archive(rows)
                self.received+=len(rows)
                for row in rows:
                    code,t=row['code'],row['stamp']
                    self.latest[code]=max(t,self.latest.get(code,t))
            bad_run=0 if reply.get('ok') else bad_run+1
            if bad_run>=3:
                self.pause=max(self.pause,time.monotonic()+min(60,5*bad_run))
            # The pilot uses one worker so its hard cap cannot be overshot.
            await asyncio.sleep(.05)

    async def collect(self):
        self.report(True)
        try:
            async with asyncio.TaskGroup() as group:
                tasks=[group.create_task(self.worker()) for _ in range(1 if self.pilot else 2)]
                while any(not t.done() for t in tasks):
                    await asyncio.sleep(3)
                    self.report(True)
        finally:
            self.report(False)


async def main(pilot):
    at=now()
    day=at.date().isoformat()
    if not sampling_window(at) or not (pilot or outage(liangmai.snapshot_circuit.status())):
        return
    root=Path(os.environ.get('GUANMAI_HEALTH_ROOT',Path.home()/'.local/share/guanmai/health'))
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (root/'rolling_quotes.lock').open('a') as lease:
        try:
            fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            if day not in await stored_calendar():
                return
            roster,pool=await scope(day)
            await liangmai.connect()
            await Run(day,roster,pool,root,pilot=pilot).collect()
        finally:
            await liangmai.close()
            await engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pilot',type=int,choices=range(1,13),default=0)
    try:
        asyncio.run(main(parser.parse_args().pilot))
    except Exception as exc:
        print('分批行情任务异常',type(exc).__name__,file=sys.stderr)
        sys.exit(1)
