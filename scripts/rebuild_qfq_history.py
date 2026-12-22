"""Resume full-vintage qfq replacements. Only verified prices enter the primary warehouse."""
import argparse
import asyncio
from contextlib import closing
from datetime import date, datetime, time as wall_time, timedelta
import fcntl
import json
import os
import sqlite3
from pathlib import Path
import sys
import time
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'backend'))
load_dotenv(Path(os.environ.get('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))
if 'GUANMAI_STATE' in os.environ:
    os.environ.setdefault('PG_HOST', str(Path(os.environ['GUANMAI_STATE'])/'socket'))
from app.liangmai.bucket import history_lane, daily_history_active
from app.liangmai.client import liangmai
from app.liangmai.parsing import records
from app.chart_feed.listing_dates import ipo_updated_on, listed_at, save_ipo_dates
from app.chart_feed import signed_daily
from app.services import daily_warehouse as daily, qfq_rebuild as qfq, qfq_archive
from app.services.data_evidence import SH
from app.services.history_repair import atomic_file
from app.services.market_session import stored_calendar, session_state
from backfill_local_history import journal, note, record_exhausted, window_directory, dated_directory


def jobs(db, recent, directory, old_journal):
    stale, gaps = set(), set()
    seen=set()
    for row in db.execute("SELECT code,json_extract(payload,'$[#-1].t'),substr(payload,-22000) FROM series WHERE adjustment='f'"):
        code, last, tail = row
        seen.add(code)
        if last < recent[-1]:
            stale.add(code)
        elif last==recent[-1] and any(d not in tail for d in recent):
            gaps.add(code)
    retries, previously_processed = set(),set()
    if old_journal.is_file():
        with closing(sqlite3.connect(old_journal.as_uri()+'?mode=ro',uri=True)) as old:
            for code,status in old.execute("SELECT code,status FROM jobs WHERE dataset='kline_vip_history' AND start=? AND end=?",
                                           ('2026-09-22','2026-11-30')):
                previously_processed.add(code)
                if status=='retry':
                    retries.add(code)
    omitted=directory-previously_processed
    groups=dict(stale_primary=stale, old_retries=retries, not_previously_queued=omitted,
                december_gaps=gaps, no_primary=directory-seen)
    groups={name:sorted(codes) for name,codes in groups.items()}
    return list(dict.fromkeys(code for names in groups.values() for code in names)),groups


def reconcile_earlier_retries(progress, warehouse, directory_by_day, calendar, start, end, dataset):
    path=daily.ROOT/'history_repair/progress.sqlite3'
    if not path.exists():
        return
    with closing(sqlite3.connect(path,timeout=5)) as old:
        for code,lo,hi in old.execute("SELECT code,start,end FROM jobs WHERE dataset='kline_vip_history' AND status='retry' AND start>=? AND end<=?",(start,end)).fetchall():
            proof=progress.execute("SELECT received FROM jobs WHERE dataset=? AND start=? AND end=? AND code=? AND status='complete'",(dataset,start,end,code)).fetchone()
            if not proof:
                continue
            primary=warehouse.execute("SELECT payload FROM series WHERE code=? AND adjustment='f'",(code,)).fetchone()
            if not primary:
                continue
            checked=warehouse.execute("SELECT detail FROM checks WHERE code=? AND start=? AND end=?",(code,start,end)).fetchone()
            validated=json.loads(checked[0]) if checked else {}
            covered={r['t'] for r in json.loads(primary[0])}|set(validated.get('suspended',[]))
            listing=listed_at(code)
            required={d for d in calendar if lo<=d<=hi and (not listing or d>=listing)
                      and (d not in directory_by_day or code in directory_by_day[d])}
            if required and required<=covered:
                with old:
                    old.execute("UPDATE jobs SET status='complete',reason='verified_single_qfq_revision',received=?,rows=? WHERE dataset='kline_vip_history' AND start=? AND end=? AND code=? AND status='retry'",
                                (proof[0],len(required),lo,hi,code))


async def run(args):
    calendar=await stored_calendar()
    recent = sorted(d for d in calendar if args.start <= d <= args.end)
    first_roster,last_roster,directory=await window_directory(args.start,args.end)
    # Only same-date verified constituent lists can exempt a date. An older list
    # or the first returned bar cannot establish an IPO/delisting date.
    dated={}
    for d in recent:
        roster,codes=await dated_directory(d)
        if roster==d:
            dated[d]=codes
    if not recent or recent[-1]!=args.end:
        raise ValueError('trading calendar does not cover target')
    root = args.output
    root.mkdir(parents=True, exist_ok=True)
    lock = (root/'worker.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    plan_path = root/'plan.json'
    with closing(daily.connect()) as db:
        if args.codes:
            scope=args.codes.split(',')
            if not set(scope)<=directory:
                raise ValueError('probe absent from dated directory')
        elif plan_path.exists():
            plan=json.loads(plan_path.read_text())
            if (plan['start'],plan['end'])!=(args.start,args.end):
                raise ValueError('checkpoint target differs')
            scope=plan['codes']
        else:
            scope,groups=jobs(db,recent,directory,daily.ROOT/'history_repair/progress.sqlite3')
            with atomic_file(plan_path) as tmp:
                tmp.write_text(json.dumps(dict(start=args.start,end=args.end,codes=scope,groups=groups,dated_roster=len(directory),first_roster=first_roster,last_roster=last_roster)))
    long_plan=root/'long-plan.json'
    if not args.codes:
        extended=json.loads(long_plan.read_text()) if long_plan.exists() else {}
        if extended and extended['end']!=args.end:
            raise ValueError('long-history checkpoint target differs')
        if extended.get('schema_version')!=2:
            previous=extended.get('eligible',{})
            with closing(daily.connect()) as db:
                extended=qfq_archive.plan(db,directory,args.end)
            extended['eligible']=previous | extended['eligible']
            with atomic_file(long_plan) as tmp:
                tmp.write_text(json.dumps(extended,ensure_ascii=False))
        wanted=extended['eligible']
        scope=list(dict.fromkeys([*scope,*wanted]))
    else:
        wanted={}
    priority=list(dict.fromkeys(c.strip() for c in args.priority_codes.split(',') if c.strip()))
    if set(priority)-set(scope):
        raise ValueError('priority code is outside the saved campaign scope')
    if not args.codes:
        from app.services.quote_calibrate import candidates
        active=[]
        previous=None
        for day in sorted(d for d in calendar if d<=args.end)[-4:]:
            if previous:
                pool,_=await candidates(datetime.combine(date.fromisoformat(day),wall_time(15),SH),previous)
                active.extend(c for c in pool if c in wanted)
            previous=day
        priority=list(dict.fromkeys([*priority,*active]))
    scope=list(dict.fromkeys([*priority,*scope]))
    dataset='single_qfq_revision'
    progress=journal(root/'progress.sqlite3')
    with closing(daily.connect()) as db:
        reconcile_earlier_retries(progress,db,dated,calendar,args.start,args.end,dataset)
    await liangmai.connect()
    lane_token=history_lane.set('historical')
    calls=0
    started=time.monotonic()
    scanned=0
    last_report=0.
    def report(phase):
        nonlocal last_report
        result=dict(at=datetime.now(SH).isoformat(),start=args.start,end=args.end,phase=phase,
                    pid=os.getpid(),first_priority=priority[0] if priority else None,total=len(scope),scanned=scanned,
                    wire_calls_this_run=calls,seconds=round(time.monotonic()-started,1),long_target=len(wanted))
        for table,label in ((dataset,'counts'),('long_qfq_revision','long_counts')):
            result[label]=dict(progress.execute('SELECT status,count(*) FROM jobs WHERE dataset=? AND start=? AND end=? GROUP BY status',
                                                 (table,args.start,args.end)))
        for dest in (root/'status.json',daily.ROOT/'history_repair/qfq-worker.json'):
            with atomic_file(dest) as tmp:tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2))
        print(json.dumps(result,ensure_ascii=False),flush=True)
        last_report=time.monotonic()

    def session_pause(now):
        # Verified trading days yield the wire to live panels/quotes for the whole
        # session; only lunch (11:30–13:00) and the 09:00–09:30 pre-open keep working.
        # Unknown calendar dates fail closed exactly like the nightly backfill.
        state = session_state(now.date().isoformat(), calendar)['state']
        hm = now.strftime('%H:%M')
        if state == 'unknown':
            # Same fail-closed window as the nightly backfill: unknown dates pause
            # during working hours, but overnight repair still runs.
            return 'unknown_calendar' if now.weekday() < 5 and '09:00' <= hm < '15:35' else None
        if state != 'open':
            return None
        if '09:30' <= hm < '11:30' or '13:00' <= hm < '15:35':
            return 'session_pause'
        return None

    async def wait_for_budget():
        while True:
            now = datetime.now(SH)
            reason = 'daily_import_pause' if daily_history_active() else session_pause(now)
            if reason is None:
                return
            # Waiting workers still publish an honest heartbeat without allocating quota.
            if time.monotonic()-last_report>=55:
                report(reason)
            await asyncio.sleep(5)

    async def fetch(code, api, start, end, *, allow_chart_signed=False):
        nonlocal calls
        await wait_for_budget()
        suffix='SZ' if code.startswith(('00','30')) else 'SH' if code.startswith(('60','68')) else 'BJ'
        params=dict(full_code=f'{code}.{suffix}', interval='d', cq='f', st=start.replace('-',''),
                    et=end.replace('-',''), lt=max(60,(date.fromisoformat(end)-date.fromisoformat(start)).days+1))
        while True:
            res=await liangmai.call(api,params,ttl=0,timeout=20)
            meta=res.get('_meta',{})
            calls+=meta.get('remoteCalls',0)
            if str(res.get('code')) not in ('429','60036'):
                break
            # Quota denial is a shared scheduling event, never a missing stock.
            await asyncio.sleep(max(1,float(meta.get('retryAfterSeconds') or 60)))
        if not res.get('ok'):
            raise RuntimeError('provider '+str(res.get('code')))
        return qfq.checked_rows(res.get('data'),code,end,allow_chart_signed=allow_chart_signed)

    async def extend_one(code,expected,excluded):
        info=wanted.get(code)
        if not info:
            return False
        key=('long_qfq_revision',args.start,args.end,code)
        prior=progress.execute('SELECT status,attempts FROM jobs WHERE dataset=? AND start=? AND end=? AND code=?',key).fetchone()
        if prior and prior['status'] not in ('retry','pending','signed_history'):
            return prior['status']=='complete'
        try:
            archive=qfq_archive.archive_dates(code,args.end)
        except (OSError,ValueError) as exc:
            note(progress,key,'unavailable',0,reason='local archive unreadable: '+type(exc).__name__)
            return False
        if not archive:
            note(progress,key,'unavailable',0,reason='no valid archive dates')
            return False
        lo=info['first']
        api='market_bj_kline' if code.startswith(('4','8','92')) else 'kline_vip_history'
        checkpoint=signed_daily.read(code)
        if checkpoint and checkpoint[1]['through']==args.end:
            stored={b['t'] for b in checkpoint[0][0]}
            if archive<=stored and expected<=stored|set(checkpoint[1]['suspended']):
                note(progress,key,'chart_complete',0,received=checkpoint[1]['received_at'],rows=len(stored),reason='verified local chart-only revision')
                return False
        attempts=prior['attempts'] if prior and prior['status']!='signed_history' else 0
        for attempt in range(attempts+1,4):
            try:
                # One vendor vintage per response. The certified archive is used
                # exclusively to verify dates, never to append prices from an old basis.
                bars,suspended=await fetch(code,api,lo,args.end,allow_chart_signed=True)
                required=archive|expected
                missing=required-bars.keys()-suspended
                if missing:
                    raise ValueError('partial_single_vintage: '+','.join(sorted(missing)[:12]))
                at=datetime.now(SH).isoformat()
                if any(b['l']<=0 for b in bars.values()):
                    with closing(daily.connect()) as db:
                        _,historic=qfq.bounds(db,code,args.end)
                    n=signed_daily.publish(code,bars,suspended,expected,archive|historic,at,args.end,api)
                    note(progress,key,'chart_complete',attempt,received=at,rows=n,reason='single signed qfq packet, charts only')
                    return False
                with closing(daily.connect()) as db:
                    n=qfq.publish(db,code,required,bars,suspended,at,lo,args.end,api,outside_roster=excluded)
                note(progress,key,'complete',attempt,received=at,rows=n)
                note(progress,(dataset,args.start,args.end,code),'complete',attempt,received=at,rows=n)
                return True
            except ValueError as exc:
                reason=str(exc)
                status='signed_history' if reason.startswith('signed_qfq_prices') else 'unavailable'
                note(progress,key,status,attempt,reason=reason)
                return False
            except RuntimeError as exc:
                status='retry' if attempt<3 else 'exhausted'
                note(progress,key,status,attempt,reason=str(exc)[:360])
                if attempt<3:
                    await asyncio.sleep(2**attempt)
        return False

    async def one(code):
        key=(dataset,args.start,args.end,code)
        prior=progress.execute('SELECT * FROM jobs WHERE dataset=? AND start=? AND end=? AND code=?',key).fetchone()
        excluded={d for d,roster in dated.items() if code not in roster}
        listing=listed_at(code)
        pre_ipo={d for d in recent if listing and d<listing}
        expected=set(recent)-excluded-pre_ipo
        if await extend_one(code,expected,excluded):
            return
        prior_gaps=prior['reason'].removeprefix('full_target: ').removeprefix('uncovered dates: ').split(',') if prior and prior['reason'] else []
        quota_only=prior and (prior['reason'] in ('provider 429','provider 60036')
                              or prior_gaps and set(prior_gaps)<=(excluded|pre_ipo))
        truncated = False
        if prior and prior['status'] in ('retry','exhausted') and not quota_only:
            with closing(daily.connect()) as db:
                first,_ = qfq.bounds(db,code,args.end)
            truncated = qfq.retry_truncated_request(first,expected,prior['reason'] or '')
        if prior and not (quota_only or truncated) and prior['status'] in ('complete','exhausted'):
            return
        # A separately verified, wider user-facing repair can satisfy this same
        # target while the campaign is paused. Re-read its stored bars before
        # allocating another transport (including on process restart).
        with closing(daily.connect()) as db:
            local=db.execute("SELECT s.payload,c.detail,c.checked_at FROM series s JOIN checks c USING(code) WHERE s.code=? AND s.adjustment='f' AND c.start<=? AND c.end=? AND c.status='complete' AND json_extract(c.detail,'$.storage')='single_qfq_revision' ORDER BY c.checked_at DESC LIMIT 1",
                             (code,args.start,args.end)).fetchone()
        if local:
            local_rows=json.loads(local[0])
            local_days={b['t'] for b in local_rows}|set(json.loads(local[1]).get('suspended',[]))
            if expected<=local_days:
                note(progress,key,'complete',prior['attempts'] if prior else 0,received=local[2],rows=len(local_rows),reason='verified local primary')
                return
        tries=(prior['attempts'] if prior and not (quota_only or truncated) else 0)
        for attempt in range(tries+1,4):
            try:
                with closing(daily.connect()) as db:
                    first,historic=qfq.bounds(db,code,args.end)
                    first=qfq.request_start(first,expected,(date.fromisoformat(args.start)-timedelta(days=730)).isoformat())
                api='market_bj_kline' if code.startswith(('4','8','92')) else 'kline_vip_history'
                # Never sell a short dated window as the historical primary.
                bars,suspended=await fetch(code,api,first,args.end)
                if historic-bars.keys() and (not bars or min(bars)>first):
                    bars,suspended={},set()
                    for lo,hi in qfq.chunks(first,args.end):
                        part,susp=await fetch(code,api,lo,hi)
                        bars=qfq.join_chunks(bars,part)
                        suspended |= susp
                at=datetime.now(SH).isoformat()
                with closing(daily.connect()) as db:
                    n=qfq.publish(db,code,expected,bars,suspended,at,args.start,args.end,api,outside_roster=excluded)
                note(progress,key,'complete',attempt,received=at,rows=n)
                return
            except (ValueError,RuntimeError) as exc:
                # A full-range response with actual missing dates must retain its retry ceiling.
                reason=('full_target: '+str(exc))[:360] if str(exc).startswith('uncovered dates: ') else str(exc)[:360]
                note(progress,key,'retry',attempt,reason=reason)
                if attempt==3:
                    await record_exhausted(key,reason)
                    note(progress,key,'exhausted',attempt,reason=reason)
                    return
                await asyncio.sleep(2**attempt)

    try:
        report('resuming')
        if ipo_updated_on()!=datetime.now(SH).date().isoformat():
            await wait_for_budget()
            receipt=await liangmai.call('basic_ipo_calendar',{},ttl=86400,timeout=16)
            calls+=receipt.get('_meta',{}).get('remoteCalls',0)
            if receipt.get('ok'):
                save_ipo_dates(records(receipt.get('data')),datetime.now(SH).isoformat())
        if priority:
            await one(priority[0])  # Dispatch the requested symbol before starting the parallel batch.
        from app.services.chart_history_priority import next_batch
        remaining=dict.fromkeys(scope)
        batches=0
        while remaining:
            batch=next_batch(remaining,datetime.now(SH).date().isoformat())
            await asyncio.gather(*(one(code) for code in batch))
            scanned+=len(batch)
            if batches%10==0 or not remaining:
                with closing(daily.connect()) as db:
                    reconcile_earlier_retries(progress,db,dated,calendar,args.start,args.end,dataset)
                report('running' if remaining else 'batch_complete')
            batches+=1
    finally:
        history_lane.reset(lane_token)
        await liangmai.close()
        progress.close()
        lock.close()

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--start',required=True);p.add_argument('--end',required=True)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--codes')
    p.add_argument('--priority-codes',default=os.environ.get('QFQ_PRIORITY',''),help='Existing campaign codes to handle first on resume')
    asyncio.run(run(p.parse_args()))
