"""One trading day of native 1m chart repair. No writes to PostgreSQL.

Run under the same environment as the collector. A future --through waits for
completed windows. Restart with the same command: recheck real partitions, not
just the checkpoint. --codes gives priority, --only-codes limits the universe.
After close use --day YYYY-MM-DD --resume-archive with the original all-market
scope. Never restart the partial live plan under a new date.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'backend'), str(ROOT)]
if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.environ.get('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))
    state = Path(os.environ.get('GUANMAI_STATE', Path.home()/'.local/share/guanmai/postgres'))
    os.environ.setdefault('PG_HOST', str(state/'socket'))
    os.environ.setdefault('PG_PORT', '55440')
    os.environ.setdefault('PG_DATABASE', 'postgres')

from sqlalchemy import text
from app.chart_feed import watch_minutes
from app.chart_feed.market_minutes import _add_live, NATIVE_MINUTES
from app.chart_feed.store import ParquetStore
from app.chart_feed.validation import validate_session
from app.database import engine
from app.liangmai.bucket import daily_history_active, history_lane
from app.liangmai.client import liangmai
from app.services import quote_calibrate as cal
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar, session_state
from scripts.backfill_local_history import dated_directory


def now():
    return datetime.now(SH)


def stamp(t):
    return t.strftime('%H:%M')


def goal(day, through, clock, calendar):
    if day != clock.date().isoformat() or not session_state(day, calendar)['is_trade_day']:
        raise ValueError('仅允许已确认的当日交易日')
    end = datetime.strptime(day+' '+through, '%Y-%m-%d %H:%M').replace(tzinfo=SH)
    slots = cal.due_minutes(end)
    if not slots or slots[-1] != end or stamp(end) != through:
        raise ValueError('截止时间须为连续交易分钟的结束时刻')
    return end


def windows(end, at, present):
    # 240 closed minutes, excluding the opening quote. Each hour contains at
    # most one contiguous wire request even if calibration has many islands.
    due = cal.due_minutes(min(end, at-timedelta(seconds=5)))
    for i in reversed(range(0, len(due), 60)):
        hour = due[i:i+60]
        gaps = [j for j, t in enumerate(hour) if t not in present]
        if gaps:
            yield hour[gaps[0]:gaps[-1]+1]


def watched(root, day, at):
    path = root/'_collector.sqlite3'
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        return [r[0] for r in db.execute('SELECT code FROM watches WHERE day=? AND expires>? ORDER BY expires DESC',
                                        (day, at.timestamp()))]


async def scope(store, day, codes, only):
    listed_day, roster = await dated_directory(day)
    if str(listed_day) != day or not roster:
        raise ValueError('缺少当日名册')
    if set(codes)-roster or (only and not codes):
        raise ValueError('请指定当日名册内的六位证券代码')
    if only:
        return list(dict.fromkeys(codes))
    views = watched(store.root, day, now())
    async with engine.connect() as conn:
        held = (await conn.execute(text("""SELECT p->>'code' FROM wb_sim_account,
            LATERAL jsonb_array_elements(state->'positions') p
            WHERE id=1 AND coalesce(p->>'closed_at','')=''"""))).scalars().all()
        signals = (await conn.execute(text("""SELECT DISTINCT code FROM wb_paper_signals
            WHERE trade_date=:day ORDER BY code"""), dict(day=day))).scalars().all()
    return list(dict.fromkeys(c for c in [*codes,*views,*held,*signals,*sorted(roster)] if c in roster))


async def archive_plan(output, day, clock, calendar):
    """Only the existing, dated all-market campaign can cross midnight."""
    if (output.name != day or not session_state(day, calendar)['is_trade_day']
            or clock < datetime.fromisoformat(day+'T15:35:00').replace(tzinfo=SH)):
        raise ValueError('仅允许已收盘的原交易日')
    saved = json.loads((output/'scope.json').read_bytes())
    checkpoint = json.loads((output/'checkpoint.json').read_bytes())
    codes = saved.get('codes')
    listed_day, roster = await dated_directory(day)
    if (any(x.get('day') != day or x.get('through') != '15:00' for x in (saved,checkpoint))
            or str(listed_day) != day or not roster or not isinstance(codes,list)
            or len(codes) != len(roster) or set(codes) != roster
            or saved.get('skipped') != [c for c in codes if cal.full_symbol(c).endswith('.BJ')]):
        raise ValueError('原批次日期、名册或范围不一致')
    # Receipts prioritise interrupted work. Never skip an instrument on the
    # strength of a receipt; an atomic file may have been replaced since then.
    previous = {}
    for name in ('receipts.jsonl','archive-receipts.jsonl'):
        if name.startswith('archive') and not (output/name).exists():
            continue
        with (output/name).open('rb') as ledger:
            for line in ledger:
                if not line.endswith(b'\n'):
                    break  # incomplete last append after interruption
                item = json.loads(line)
                code = item['code']
                if code not in roster or item.get('trade_day',item['checked_at'][:10]) != day:
                    raise ValueError('收件凭据与原批次不一致')
                previous[code] = item
        if not previous:
            raise ValueError('缺少原批次收件凭据')
    return codes, previous


def archive_pause(at, calendar):
    # Let all auction, live and close jobs run first. Leave more than a
    # transport deadline to drain before 09:00. Unknown weekdays fail closed.
    if not '08:55' <= stamp(at) < '15:35':
        return 0
    if session_state(at.date().isoformat(), calendar)['state'] == 'closed':
        return 0
    return (at.replace(hour=15,minute=35,second=0,microsecond=0)-at).total_seconds()


class Pace:
    def __init__(self, rpm, archive_calendar=None, shared=None):
        # Intraday sweeps share the live gateway and stay at 50/min. A post-close
        # archive pass may use up to 100/min: the standard lane still caps at
        # safe_rate (120/min) under the global 180/min budget, and live traffic
        # is near zero after 15:35. The BJ adapter keeps its own 10/min ceiling.
        ceiling = 100 if archive_calendar is not None else 50
        if not 1 <= rpm <= ceiling:
            raise ValueError(f'每分钟最多{ceiling}次')
        # Allow for the 13 s request deadline (including waiting for the
        # shared gateway). At most rpm starts even if delayed sends bunch up.
        self.spacing = 74/rpm
        self.after = 0
        self.lock = asyncio.Lock()
        self.archive_calendar = archive_calendar
        self.shared = shared

    def reserve(self):
        """Share one pacing clock across dates. No lock held through lunch or HTTP."""
        if self.shared is None:
            return 0
        with self.shared.open('a+') as guard:
            fcntl.flock(guard,fcntl.LOCK_EX)
            guard.seek(0)
            after = float(guard.read() or '0')
            current = time.time()
            if after > current:
                return after-current
            guard.seek(0)
            guard.truncate()
            guard.write(str(current+self.spacing))
            guard.flush()
            return 0

    async def wait(self):
        async with self.lock:
            # Do not burn through the queue while the shared historical
            # channel is reserved for opening quotes or the daily import.
            while True:
                await asyncio.sleep(max(0,self.after-time.monotonic()))
                at = now()
                if self.archive_calendar is not None and (wait := archive_pause(at,self.archive_calendar)):
                    self.pause(wait)
                elif (self.archive_calendar is None and '09:28' <= stamp(at) < '10:00'
                      or await asyncio.to_thread(daily_history_active)):
                    self.pause(30)
                if time.monotonic() < self.after:
                    continue
                if wait := await asyncio.to_thread(self.reserve):
                    self.pause(wait)
                else:
                    break
            self.after = time.monotonic()+self.spacing

    def pause(self, seconds):
        self.after = max(self.after, time.monotonic()+seconds)


def local(store, code, day, at):
    rows = store.read_frequency(code,day,'1m')
    verified = validate_session(code,day,'1m',rows,now=at)
    # Display coverage only. Imported minutes retain the import_time grade;
    # they never enter calibration or count as live market snapshots.
    return {quote_time(r['time']) for r in verified.rows
            if r['source'] in NATIVE_MINUTES or r['source']=='本地归档原生1分钟'}


async def _snapshot_suspended(day):
    """当日全市场快照里价格或成交量为 0 的代码（停牌/无成交）。"""
    from sqlalchemy import text
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""
            SELECT DISTINCT (x->>'dm') AS dm
            FROM wb_evidence e, jsonb_array_elements(e.payload::jsonb) x
            WHERE e.api='market_snapshot_all' AND e.trade_date=:day
              AND e.status IN ('ready','local')
              AND (COALESCE((x->>'v')::numeric,0)<=0 OR COALESCE((x->>'p')::numeric,0)<=0)
        """), dict(day=day))).scalars().all()
    return {str(r)[:6] for r in rows if r}


async def suspended(day, codes):
    """停牌（当日无成交）的标的不算分钟缺口。

    证据两条：当日全市场快照里 p 或 v 为 0（停牌/无成交）；或日线仓当日成交量 0 /
    校验元数据记 suspended。上游对它们返回 0 根是正确结果，不能计进 incomplete。
    """
    from app.chart_feed.local_daily import _unified
    from app.liangmai.parsing import number
    wanted = set(codes)
    if not wanted:
        return set()
    out = set()
    try:
        out |= await _snapshot_suspended(day) & wanted
    except Exception:  # noqa: BLE001 — 快照不可读时退回日线仓判断
        pass
    cutoff = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    for code in sorted(wanted - out):
        try:
            revision, meta = _unified(code, cutoff)
        except Exception:  # noqa: BLE001 — 日线仓读不到时按正常缺口处理
            continue
        if day in meta.get('suspended', ()):
            out.add(code)
            continue
        if not revision:
            continue
        last = (revision[0] if isinstance(revision, tuple) else revision)[-1]
        if last.get('t') == day and (number(last.get('v')) or 0) <= 0:
            out.add(code)
    return out


def fill_dated_zip(store, code, day, due):
    from app.chart_feed import local_zip
    from app.chart_feed.partition_index import rows_fingerprint
    from app.chart_feed.models import BarBatch
    from scripts.import_minute_warehouse import _rows_from_zip, _source_stamp
    before = due - local(store,code,day,now())
    if not before:
        return 0, 0, 'local'
    # Only today's named archive, never a nearest day or an undated tick.
    member, (folder, _) = local_zip._folders(code,1)
    path = folder/day[:7]/(day.replace('-','')+'_1min.zip')
    revision = local_zip._version(path)
    if not revision:
        return 0, len(before), 'zip_missing'
    raw = local_zip._read(path,member,day,1,revision)
    if not raw or local_zip._version(path)!=revision:
        return 0, len(before), 'member_unavailable'
    rows = [r for r in _rows_from_zip(raw,code,day,'1m') if quote_time(r['time']) in before]
    if not rows:
        return 0, len(before), 'no_additions'
    prior = _source_stamp(store,code,day,'1m')
    if prior and prior.get('origin')!='netdisk_zip':
        return 0, len(before), 'existing_receipt'
    observed = now().isoformat()
    stamp = dict(origin='netdisk_zip', revision=raw[0]['source_fetched_at'],
                 content_hash=rows_fingerprint(rows), observed_kind='import_time',
                 observed_at=observed, first_received='unknown', missing_only=True)
    batch = BarBatch(code,'1m',rows,dict(observed_at=observed,observed_kind='import_time',warnings=[]))
    store.upsert(batch,missing_only=True,import_stamp=stamp)
    left = due - local(store,code,day,now())
    return len(before-left), len(left), 'readback'


def zip_sweep(store, output, end, codes):
    """Local-only close pass, including Beijing. Never calls the gateway."""
    day=end.date().isoformat()
    due=set(cal.due_minutes(end))
    counts=Counter(complete=0, checked=0, filled=0)
    gaps={}
    for code in codes:
        added,missing,reason=fill_dated_zip(store,code,day,due)
        counts['checked']+=1
        counts['filled']+=added
        counts[reason]+=1
        if missing:
            gaps[code]=missing
        else:
            counts['complete']+=1
        if counts['checked']%100==0 or counts['checked']==len(codes):
            save(output/'zip-checkpoint.json',dict(day=day,at=now().isoformat(),total=len(codes),
                 remaining_minutes=sum(gaps.values()),missing=gaps,**counts))
    print(json.dumps(dict(day=day,**counts)),flush=True)


async def one(store, code, end, pace, calibration, *, archive=False, prior=None):
    day = end.date().isoformat()
    at = now()
    cutoff = min(end,at-timedelta(seconds=5))
    due = set(cal.due_minutes(cutoff))
    candles = {}
    if not archive:
        _add_live(candles, code, at, {stamp(t) for t in due}, (), calibration)
    known = {quote_time(r['time']) for r in candles.values()}
    native = await asyncio.to_thread(local,store,code,day,at)
    if (archive and prior and prior.get('retry_after') and at < quote_time(prior['retry_after'])
            and prior['missing'] == [stamp(t) for t in sorted(due-native)]):
        # A repeated activation must not poll a persistently empty response.
        # A changed local partition, including corruption/loss, bypasses this.
        return {**prior, 'deferred':True, 'attempts':[], 'added':0}
    attempts, added = [], 0
    whole_day = archive and due == set(cal.due_minutes(end))
    if whole_day:
        # 2026-12-14 实测：VIP 单日一次可拉全天 240/241 根（含收盘竞价根），
        # 跨午休也没问题。整日缺口一次请求；失败再退回小时分段逐段重试。
        plan = [sorted(due - (known|native))] if due - (known|native) else []
    else:
        plan = list(windows(end,at,known|native))
    fell_back = False
    while plan:
        slots = plan.pop(0)
        if not slots:
            continue
        await pace.wait()
        if not archive and now().date() != end.date():
            raise RuntimeError('跨日，暂停补采')
        lane = history_lane.set('historical')
        try:
            reply = await watch_minutes.request(code,slots,False,
                                                budget=45 if whole_day and len(slots)>60 else None)
        finally:
            history_lane.reset(lane)
        received = now()
        if not archive and received.date() != end.date():
            raise RuntimeError('跨日，停止发布')
        meta = reply.get('_meta') or {}
        status = str(reply.get('code'))
        if status in ('401','403','token_missing','not_connected'):
            raise RuntimeError('网关认证或连接不可用')
        if status in ('429','60036'):
            pace.pause(max(15,float(meta.get('retryAfterSeconds') or 0)))
        elif not reply.get('ok'):
            pace.pause(5)
        item = dict(first=stamp(slots[0]), last=stamp(slots[-1]), received_at=received.isoformat(),
                    requests=meta.get('remoteCalls'), result='failed')
        attempts.append(item)
        if not reply.get('ok'):
            item['result'] = status if status in ('429','60036','timeout','502','500') else 'gateway_error'
            if whole_day and not fell_back and len(slots) > 60 and status not in ('429','60036'):
                # 全天单发失败（超时/网关错误）：退回小时分段继续本轮，
                # 避免一次慢请求拖死整只股票。429 不回落，避免放大调用量。
                fell_back = True
                plan = list(windows(end,at,known|native))
                continue
            break
        batch = watch_minutes.decode(code,day,slots,reply,received)
        item['received'] = len(batch.rows)
        if batch.rows:
            count = await asyncio.to_thread(store.upsert,batch,missing_only=True)
            item.update(result='received', inserted=count)
            added += count
        else:
            item['result'] = 'no_valid_minutes'
    if attempts:
        native = await asyncio.to_thread(local,store,code,day,now())
    missing = due - native - known
    return dict(code=code,trade_day=day,archive=archive,
                through=stamp(max(due)) if due else None,checked_at=now().isoformat(),
                due=len(due),native=len(native & due),calibrated_only=len((known-native)&due),
                missing=[stamp(t) for t in sorted(missing)],added=added,attempts=attempts)


def save(path, data):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')
    os.replace(temp,path)


async def run(store, end, codes, pace, output, *, previous=None, workers=2):
    day = end.date().isoformat()
    archive = previous is not None
    if workers not in range(2,5) or workers>2 and not archive:
        raise ValueError('盘中固定2路，归档可选2–4路')
    output.mkdir(parents=True,exist_ok=True)
    skip = [c for c in codes if cal.full_symbol(c).endswith('.BJ')]
    excluded = set(skip)
    active = [c for c in codes if c not in excluded]
    if not archive:
        save(output/'scope.json',dict(day=day,through=stamp(end),codes=codes,
             skipped=skip,reason='北交所使用单独行情适配器，未核验 VIP 分钟源，不计补齐'))
    stats = Counter(added=0,requests_planned=0,confirmed_remote_calls=0)
    latest = {}
    report = output/'checkpoint.json'
    # Write one append-only log, never a lock/receipt file per security.
    ledger_path = output/('archive-receipts.jsonl' if archive else 'receipts.jsonl')
    if archive and ledger_path.exists():
        # A process stop can leave the last JSON object incomplete. Never
        # concatenate the next record with those bytes or alter the live log.
        with ledger_path.open('rb+') as prior_log:
            for line in prior_log:
                if not line.endswith(b'\n'):
                    prior_log.truncate(prior_log.tell()-len(line))
    with ledger_path.open('a',encoding='utf-8') as ledger:
        def checkpoint(state):
            summary = dict(day=day,at=now().isoformat(),through=stamp(end),state=state,archive=archive,
                           supported=len(active),skipped=len(skip),unique_checked=len(latest),
                           unchecked=len(active)-len(latest),**stats)
            save(report,summary)
            print(json.dumps(summary,ensure_ascii=False),flush=True)

        async def sweep(queue, *, last_retry=False):
            stats['checked_in_pass'] = 0
            stats['pass_size'] = len(queue)
            checkpoint('running')
            for start in range(0,len(queue),50):
                part = queue[start:start+50]
                calibrated = {} if archive else await cal.read_minutes(part, day, now())
                pending = iter(part)
                async def worker():
                    for code in pending:
                        result = await one(store,code,end,pace,calibrated.get(code,[]),archive=archive,
                                           prior=previous.get(code) if archive else None)
                        if archive and last_retry and result['missing'] and result['attempts']:
                            wait = 6*3600 if all(a['result']=='no_valid_minutes' for a in result['attempts']) else 300
                            result['retry_after'] = (now()+timedelta(seconds=wait)).isoformat()
                        latest[code] = result
                        if result.get('deferred'):
                            stats['deferred'] += 1
                        elif archive and not result['attempts']:
                            stats['local_verified'] += 1
                        else:
                            ledger.write(json.dumps(result,ensure_ascii=False)+'\n')
                            ledger.flush()
                        stats['checked_in_pass'] += 1
                        stats['added'] += result['added']
                        stats['requests_planned'] += len(result['attempts'])
                        stats['confirmed_remote_calls'] += sum(a['requests'] or 0 for a in result['attempts'])
                        stats['unknown_wire_count'] += sum(a['requests'] is None for a in result['attempts'])
                        if stats['checked_in_pass'] in (1,5) or stats['checked_in_pass']%25 == 0:
                            checkpoint('running')
                async with asyncio.TaskGroup() as group:
                    for _ in range(workers):
                        group.create_task(worker())

        planned = cal.due_minutes(end)
        if archive:
            stats['prior_records'] = len(previous)
            # Recheck the previously completed partitions first; no traffic
            # for complete native 240-minute sets. Preserve scope order.
            await sweep(sorted(active,key=lambda c: previous.get(c,{}).get('native')!=240))
        while active and not archive:
            at = now()
            if at.date()!=end.date():
                checkpoint('interrupted')
                return
            due = cal.due_minutes(min(end,at-timedelta(seconds=5)))
            if due:
                await sweep(active)
                if len(due)==len(planned):
                    break
            # No hot polling for future bars. Resume at the next fully closed
            # segment; a long sweep that crossed a boundary resumes immediately.
            until = planned[min(len(planned), (len(due)//60+1)*60)-1]+timedelta(seconds=5)
            checkpoint('waiting_for_completed_window')
            await asyncio.sleep(max(0,(until-now()).total_seconds()))
        for delay in (30,120):
            retry = [code for code in active if latest[code]['missing'] and not latest[code].get('deferred')]
            if not retry:
                break
            checkpoint('retry_backoff')
            await asyncio.sleep(delay)
            await sweep(retry,last_retry=delay==120)
        pending = [code for code,r in latest.items() if r['missing']]
        paused = await suspended(day, pending) if archive and pending else set()
        gaps = {code:r['missing'] for code,r in latest.items() if r['missing'] and code not in paused}
        save(output/'gaps.json',dict(day=day,through=stamp(end),missing=gaps,unsupported=skip,
                                    suspended=sorted(paused)))
        stats.update(complete=len(active)-len(gaps)-len(paused),incomplete=len(gaps),
                     missing_minutes=sum(map(len,gaps.values())),suspended=len(paused),
                     disk_complete=sum(r['native']==len(planned) for r in latest.values()),
                     disk_native_minutes=sum(r['native'] for r in latest.values()),
                     calibrated_only_minutes=sum(r['calibrated_only'] for r in latest.values()))
        checkpoint('partial' if gaps or skip else 'complete')


async def cli(args):
    try:
        if date.fromisoformat(args.day).isoformat() != args.day:
            raise ValueError('日期格式须为 YYYY-MM-DD')
        if (args.resume_archive or args.zip_only) and (args.codes or args.only_codes or args.through is not None):
            raise ValueError('归档续跑禁止改范围')
        if not args.resume_archive and args.workers != 2:
            raise ValueError('盘中固定两路')
        calendar = await stored_calendar()
        store = ParquetStore()
        output = store.root/'_today_repair'/args.day
        previous = None
        if args.zip_only:
            # A separate job lock allows the API worker to continue. The
            # per-partition publication lock rechecks each absent key on write.
            codes,_=await archive_plan(output,args.day,now(),calendar)
            end=datetime.fromisoformat(args.day+'T15:00:00').replace(tzinfo=SH)
            with (output/'zip.lock').open('a') as lease:
                fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
                await asyncio.to_thread(zip_sweep,store,output,end,codes)
            return
        if args.resume_archive:
            if not (output/'job.lock').is_file():
                # Post-close auto-start: no campaign exists yet today. Create
                # the full-market scope under the same archive semantics so
                # run() does one bounded sweep instead of waiting for future
                # minutes. goal() still rejects non-trading days and a clock
                # before the requested cutoff.
                end = goal(args.day,args.through or '15:00',now(),calendar)
                output.mkdir(parents=True,exist_ok=True)
                fresh = True
            else:
                end = datetime.fromisoformat(args.day+'T15:00:00').replace(tzinfo=SH)
                fresh = False
        else:
            end = goal(args.day,args.through or '15:00',now(),calendar)
            output.mkdir(parents=True,exist_ok=True)
            fresh = False
        with (output/'job.lock').open('a') as lease:
            fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if args.resume_archive and not fresh:
                codes,previous = await archive_plan(output,args.day,now(),calendar)
            else:
                codes = await scope(store,args.day,[c for group in args.codes for c in group.split(',')],args.only_codes)
                if args.resume_archive:
                    # An empty prior map keeps archive semantics (one bounded
                    # sweep, 4 workers allowed) without any receipt history.
                    previous = {}
                    # Persist the same dated scope a live pass would write, so
                    # later --resume-archive fires can verify and continue it.
                    skip = [c for c in codes if cal.full_symbol(c).endswith('.BJ')]
                    save(output/'scope.json',dict(day=args.day,through=stamp(end),codes=codes,
                         skipped=skip,reason='北交所使用单独行情适配器，未核验 VIP 分钟源，不计补齐'))
            await liangmai.connect()
            pace = Pace(args.rpm,calendar if args.resume_archive else None,output.parent/'backfill.lock')
            await run(store,end,codes,pace,output,previous=previous,workers=args.workers)
    finally:
        await liangmai.close()
        await engine.dispose()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day',required=True)
    parser.add_argument('--through')
    parser.add_argument('--codes',nargs='+',default=[])
    parser.add_argument('--only-codes',action='store_true')
    parser.add_argument('--rpm',type=int,default=50)
    # Archive passes may raise this to 100; intraday cli() still forces <=50
    # through Pace's own ceiling.
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--resume-archive',action='store_true')
    mode.add_argument('--zip-only',action='store_true',help='收盘后只核对原名册当日一分钟包，含北证')
    parser.add_argument('--workers',type=int,choices=(2,3,4),default=2)
    return parser.parse_args(argv)


if __name__=='__main__':
    try:
        asyncio.run(cli(parse_args()))
    except Exception as exc:
        # Do not send request URLs, headers or database credentials to journald.
        print('当日分钟补齐已停止',type(exc).__name__,file=sys.stderr)
        sys.exit(1)
