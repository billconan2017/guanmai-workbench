"""Bounded supplemental native minutes, kept separate from cumulative market snapshot counters."""
import asyncio
from collections import deque
from datetime import date, datetime, time, timedelta
import json
import logging
import math
import re

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.database import engine
from app.liangmai.bar_units import verified_lots
from app.liangmai.client import liangmai
from app.liangmai.parsing import number, records, source_date
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar
from app.services.market_minute_store import DAY_LOCK, record_gap

log=logging.getLogger(__name__)
TASK=None
SLOW_SWEEP_SECONDS=1.0
attempted={}
window_turns={}
queued_timeout={}
recent_starts=deque()
partition_revisions={}
failures={}
circuit={}
local_cursor={}
next_remote=None


def session(at):
    t=at.strftime("%H:%M")
    return at.weekday()<5 and ("09:30"<=t<"11:30" or "13:00"<=t<"15:00")


def normalized_minutes(code,data,api,at,*,latest_only=True,day=None):
    """Native end labels, positive OHLC, one business day; never promote a provisional current bar.

    `day` is the BUSINESS day of the bars (defaults to the receipt day, which is
    correct for live collection). Cross-day repair passes the historical day
    explicitly: the receipt instant stays the real landing time (observed_at),
    but the date filter must follow the business day or every historical row
    would be dropped. No bar may end after the actual receipt.
    """
    bounds=(("09:30","11:30"),("13:00","15:00"))
    at=at.astimezone(SH)
    business=date.fromisoformat(str(day)) if day is not None else at.date()
    floor=at.replace(second=0,microsecond=0)
    by_stamp={}
    conflicts=set()
    for raw in records(data):
        t=quote_time(raw.get("t"))
        if (t is None or t.date()!=business or t>floor or
            t.second or t.microsecond or
            not any(a<t.strftime("%H:%M")<=b for a,b in bounds)):
            continue
        if any(raw.get(k) is not None and str(raw[k]).split(".")[0]!=code for k in ("code","dm","full_code","ts_code")):
            continue
        if str(raw.get("interval","1")) not in ("1","1m") or raw.get("cq","n")!="n" or number(raw.get("sf",0))!=0:
            continue
        o,h,l,c,v,a=(number(raw.get(k)) for k in ("o","h","l","c","v","a"))
        if None in (o,h,l,c,v) or not 0<l<=min(o,c)<=max(o,c)<=h or v<0 or (a is not None and a<0):
            continue
        proven=verified_lots([dict(v=v,a=a,h=h,l=l)])
        row=dict(minute=t.isoformat(),open=o,high=h,low=l,price=c,volume_native=v,
                 volume_lots=v if proven else None,amount=a if proven else None,source_api=api)
        if t in by_stamp and by_stamp[t]!=row:
            conflicts.add(t)
        by_stamp[t]=row
    clean=[by_stamp[t] for t in sorted(by_stamp) if t not in conflicts]
    return clean[-5:] if latest_only else clean


async def save_minutes(code,at,rows,*,evidence_id=None,day=None):
    if not rows:
        return 0
    from app.services.market_minute_archive import calibrated_path
    # Business day of the bars: live collection defaults to the receipt day;
    # cross-day repair of a historical session passes that session explicitly.
    # Check the business date before choosing the lock or clearing any gaps.
    at=at.astimezone(SH)
    business=date.fromisoformat(str(day)) if day is not None else at.date()
    for r in rows:
        minute=quote_time(r.get('minute'))
        if minute is None or minute.date()!=business or minute>at:
            raise ValueError('校准分钟与业务日或实际收件时间不符')
    async with engine.begin() as conn:
        await conn.execute(DAY_LOCK,{"lock_day":int(business.strftime("%Y%m%d"))})
        if calibrated_path(business).is_file():
            raise ValueError("calibration day already archived")
        result=await conn.execute(text("""WITH incoming AS (
             SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(minute timestamptz,open numeric,high numeric,
             low numeric,price numeric,volume_native numeric,volume_lots numeric,amount numeric,source_api text))
             INSERT INTO wb_market_minute_calibration
             (trade_date,code,minute,observed_at,open,high,low,price,volume_native,volume_lots,amount,source_api,evidence_id)
             SELECT :day,:code,i.minute,:at,i.open,i.high,i.low,i.price,i.volume_native,i.volume_lots,i.amount,i.source_api,:evidence_id
             FROM incoming i LEFT JOIN LATERAL (SELECT c.* FROM wb_market_minute_calibration c WHERE
                c.trade_date=:day AND c.code=:code AND c.minute=i.minute AND c.observed_at<=:at ORDER BY c.observed_at DESC LIMIT 1
             ) old ON true WHERE old.minute IS NULL OR (old.open,old.high,old.low,old.price,old.volume_native,
             old.volume_lots,old.amount,old.source_api) IS DISTINCT FROM (i.open,i.high,i.low,i.price,i.volume_native,
             i.volume_lots,i.amount,i.source_api) ON CONFLICT DO NOTHING"""),
             dict(rows=json.dumps(rows),day=business,code=code,at=at,evidence_id=evidence_id))
        gaps=[f"{business}:{code}:{r['minute'][11:16]}" for r in rows if r["volume_lots"] is not None]
        if gaps:
            await conn.execute(text("DELETE FROM data_gaps WHERE dataset='calibration_1m' AND key=ANY(CAST(:keys AS text[]))"),
                               dict(keys=gaps))
        return result.rowcount


async def seed_local(day,pool,until):
    # five_day_chart is the sole writer of this key: it stores native kline_vip_history
    # 1m cq=n. Read the append-only receipt and its real arrival, not file mtime.
    if not pool:
        return
    keys=["chart_intraday_1:"+code for code in pool]
    cursor=min((local_cursor.get((day,k),0) for k in keys),default=0)
    async with engine.connect() as conn:
        packets=(await conn.execute(text("""SELECT id,api,payload,fetched_at FROM wb_evidence_history
            WHERE trade_date=:day AND api=ANY(CAST(:keys AS text[])) AND status='ready' AND fetched_at<=:until
            AND id>:cursor ORDER BY id LIMIT 40"""),dict(day=day,keys=keys,until=until,cursor=cursor))).mappings().all()
    for p in packets:
        if p["id"]<=local_cursor.get((day,p["api"]),0):
            continue
        code=p["api"].partition(":")[2]
        at=p["fetched_at"].astimezone(SH)
        rows=normalized_minutes(code,p["payload"],"kline_vip_history",at,latest_only=False,day=day)
        if rows:
            await save_minutes(code,at,rows,evidence_id=p["id"],day=day)
    # Never skip newly added candidates just because older members advanced their cursor.
    for k in keys:
        local_cursor[day,k]=max(local_cursor.get((day,k),0),packets[-1]["id"] if packets else cursor)


async def read_minutes(codes,day,asof):
    """Use only revisions received by the requested cutoff, including the archived version stream."""
    from app.services.market_minute_archive import calibrated_path,read_calibrated
    d=date.fromisoformat(str(day))
    at=quote_time(asof)
    output={c:[] for c in codes}
    if not codes or at is None:
        return output
    path=calibrated_path(d)
    if path.is_file():
        data=await asyncio.to_thread(read_calibrated,path,codes,at)
    else:
        try:
            async with engine.connect() as conn:
                result=await conn.execute(text("""SELECT DISTINCT ON(code,minute) * FROM wb_market_minute_calibration
                    WHERE trade_date=:d AND code=ANY(CAST(:codes AS varchar[])) AND observed_at<=:at AND minute<=:at
                    ORDER BY code,minute,observed_at DESC"""),dict(d=d,codes=list(codes),at=at))
                data=list(result.mappings())
        except DBAPIError as exc:
            if getattr(exc.orig,"sqlstate",None)!="42P01":
                raise
            return output
    for r in data:
        t=r["minute"].astimezone(SH)
        output[r["code"]].append(dict(t=t.strftime("%Y-%m-%d %H:%M:%S"),o=float(r["open"]),h=float(r["high"]),
            l=float(r["low"]),c=float(r["price"]),v=number(r["volume_lots"]),amount=number(r["amount"]),
            source=r["source_api"],quality="calibrated",source_at=t.isoformat(),observed_at=r["observed_at"].astimezone(SH).isoformat()))
    return output


async def candidates(at,previous):
    async with engine.connect() as conn:
        current=(await conn.execute(text("""SELECT code,min(created_at) AS first FROM wb_paper_signals
            WHERE trade_date=:d AND created_at<=:at GROUP BY code ORDER BY first,code"""),dict(d=at.date().isoformat(),at=at))).scalars().all()
        batch=await conn.scalar(text("""SELECT payload FROM wb_paper_batches WHERE phase='review' AND trade_date=:d
            AND created_at<=:at AND (created_at AT TIME ZONE 'Asia/Shanghai')::date=CAST(:d AS date)"""),dict(d=previous,at=at)) if previous else {}
        pool=list(dict.fromkeys(c for c in [*current,*[r.get("code") for r in (batch or {}).get("rows",[])]] if
                               isinstance(c,str) and re.fullmatch(r"\d{6}",c)))[:60]
    # The second slot used to be the turnover ranking for market_tick_today.
    # That endpoint never produced a verified row, so the collector only needs
    # the pool. The two-tuple shape stays for the existing callers.
    return pool,[]


def pulse(code,data,at,candles):
    # The history endpoint does not assert volume units. For today's endpoint the
    # provider documents ts=1 buy, 2 sell, 0 neutral. Corroborate the volume scale
    # against the native, independent 1m candle turnovers for these exact three completed minutes.
    end=at.replace(second=0,microsecond=0)
    begin=end-timedelta(minutes=3)
    result=dict(day=at.date(),code=code,at=end,observed=at,source_at=None,buy=None,sell=None,net=None,
                quality="unverified",reason="three complete native minutes and matching tick units required",trades=0)
    if not any(a<=begin.time() and end.time()<=b for a,b in ((time(9,30),time(11,30)),(time(13),time(15)))):
        return result
    minutes={}
    for r in candles:
        t=quote_time(r["t"])
        if begin<t<=end and r["amount"] is not None and r["v"] is not None and r["amount"]>0:
            minutes[t]=r
    trades=[]
    totals={end-timedelta(minutes=i):[0.,0.] for i in range(3)}
    for raw in records(data):
        if source_date(raw.get("d"))!=at.date().isoformat():
            continue
        if any(raw.get(k) and str(raw[k]).split(".")[0]!=code for k in ("code","ts_code","dm")):
            result["reason"]="tick symbol mismatch"
            return result
        t=quote_time(f"{at.date().isoformat()} {raw.get('t','')}")
        if t is None:
            result["reason"]="unsupported tick time"
            return result
        if t>at:
            result["reason"]="tick comes from the future"
            return result
        result["source_at"]=max(result["source_at"] or t,t)
        if not begin<=t<end:
            continue
        v,p=number(raw.get("v")),number(raw.get("p"))
        if None in (v,p) or v<0 or p<=0:
            result["reason"]="invalid tick price or quantity"
            return result
        bucket=t.replace(second=0,microsecond=0)+timedelta(minutes=1)
        totals[bucket][0]+=p*v
        totals[bucket][1]+=v
        if v:
            trades.append((p*v,str(raw.get("ts"))))
    result["trades"]=len(trades)
    if result["source_at"] is None or result["source_at"]<begin:
        result["reason"]="no dated ticks in the requested three-minute window"
        return result
    if len(minutes)!=3:
        return result
    compatible=[scale for scale in (1,100) if all(
        math.isclose(scale*a,minutes[t]["amount"],rel_tol=.0005,abs_tol=1) and
        math.isclose(scale*q,100*minutes[t]["v"],rel_tol=.0005,abs_tol=50)
        for t,(a,q) in totals.items())]
    if len(compatible)!=1 or not trades:
        return result
    large=[(v*compatible[0],side) for v,side in trades if v*compatible[0]>=1000000]
    if any(side not in ("0","1","2") for _,side in large):
        result["reason"]="unknown side on a large trade"
        return result
    buy=sum(v for v,s in large if s=="1")
    sell=sum(v for v,s in large if s=="2")
    return dict(result,buy=buy,sell=sell,net=buy-sell,quality="verified",reason=None)


async def save_pulse(row):
    async with engine.begin() as conn:
        await conn.execute(text("""INSERT INTO wb_tick_pulse(trade_date,code,at,observed_at,source_at,big_buy,big_sell,net,quality,reason,source_api,trades)
              VALUES(:day,:code,:at,:observed,:source_at,:buy,:sell,:net,:quality,:reason,'market_tick_today',:trades) ON CONFLICT DO NOTHING"""),row)


def due_minutes(at):
    """Completed, end-labelled native minutes. The auction and recess are not candles."""
    ends=[]
    for begin,close in ((time(9,30),time(11,30)),(time(13),time(15))):
        t=datetime.combine(at.date(),begin,SH)+timedelta(minutes=1)
        limit=min(at.replace(second=0,microsecond=0),datetime.combine(at.date(),close,SH))
        while t<=limit:
            ends.append(t)
            t+=timedelta(minutes=1)
    return ends


def missing_ranges(at,present):
    missing=[t for t in due_minutes(at) if t not in present]
    spans=[]
    for t in missing:
        if spans and t-spans[-1][-1]==timedelta(minutes=1):
            spans[-1].append(t)
        else:
            spans.append([t])
    return sorted(spans,key=lambda span:(-len(span),span[0]))


def full_symbol(code):
    suffix="SH" if code.startswith(("60","68")) else "SZ" if code.startswith(("00","30")) else "BJ"
    return code+"."+suffix


def minute_request(code,api,slots=()):
    if api not in ('kline_vip_history','kline_history') or not slots:
        raise ValueError('分钟校准只支持有起止时间的历史分段')
    # 2026-12-14 实测：VIP 单日一次可拉全天 240/241 根；跨午休的缺口也允许
    # 一次请求（服务端按时间戳返回，repair_rows 只取 wanted 分钟）。标准
    # kline_history 维持 60 根上限。跨日请求网关仍不支持，由调用方保证单日。
    ceiling = 241 if api=='kline_vip_history' else 60
    if len(slots)>ceiling:
        raise ValueError(f'每次仅允许一个连续分段，最多 {ceiling} 根')
    if api!='kline_vip_history' and any(b-a!=timedelta(minutes=1) for a,b in zip(slots,slots[1:])):
        raise ValueError('每次仅允许一个连续分段，最多 60 根')
    if len({t.date() for t in slots})>1:
        raise ValueError('一分钟历史单次请求仅限单日')
    # Left edge is inclusive locally even when the provider excludes its start.
    return dict(full_code=full_symbol(code),interval="1",cq="n",lt=len(slots),
                st=(slots[0]-timedelta(minutes=1)).strftime("%Y%m%d%H%M%S"),
                et=slots[-1].strftime("%Y%m%d%H%M%S"))


def repair_rows(code,api,data,received,slots,*,day=None):
    if api not in ('kline_vip_history','kline_history'):
        return []
    wanted=set(slots)
    rows=normalized_minutes(code,data,api,received,latest_only=False,day=day)
    return [r for r in rows if quote_time(r["minute"]) in wanted]


async def restore_partitions(day,codes,observed):
    """Fill genuine native 1m only; a file revision is not an original per-bar receipt."""
    from app.chart_feed.store import ParquetStore
    store=ParquetStore()
    counts={}
    # Read genuine old minute partitions with their recorded provider labels.
    native={"kline_latest","kline_history","kline_vip_history","market_bj_kline"}
    revisions={}
    for code in codes:
        p=store._path(code,str(day),"1m")
        try:
            file_stat=p.stat()
        except FileNotFoundError:
            continue
        rev=(file_stat.st_ino,file_stat.st_mtime_ns,file_stat.st_size)
        if partition_revisions.get((str(day),code))!=rev:
            revisions[code]=rev
    if not revisions:return counts
    existing=await read_minutes(list(revisions),day,observed)
    for code,rev in revisions.items():
        rows=await asyncio.to_thread(store.read_frequency,code,str(day),"1m")
        present={quote_time(r["t"]) for r in existing.get(code,())}
        receipt=datetime.now(SH)
        by_source={}
        for r in rows:
            source=r.get("source")
            if (source not in native or r.get("frequency")!="1m" or r.get("date")!=str(day) or r.get("code")!=code
                    or quote_time(r["time"]) in present or r.get("volume_lots") is None):
                continue
            by_source.setdefault(source,[]).append(dict(t=r["time"],o=r["open"],h=r["high"],l=r["low"],c=r["close"],
                                                        v=r["volume_lots"],a=r["amount_yuan"],code=code))
        for source,values in by_source.items():
            clean=normalized_minutes(code,values,"local_parquet:"+source,receipt,latest_only=False,day=day)
            counts[code]=counts.get(code,0)+await save_minutes(code,receipt,clean,day=day)
        partition_revisions[str(day),code]=rev
    return counts


def plan(pool,top,at,*,limit=20,unseeded=()):
    """Bound one requested slice. The live collector supplies the full 60-symbol cap.

    Only native minutes are planned. market_tick_today produced three trading
    days of unverified pulses with no verified row, so the collector no longer
    spends a lane on it. top is still accepted for the existing callers.
    """
    def due(c,kind,ttl):
        prev=attempted.get((kind,c))
        return prev is None or (at-prev).total_seconds()>=ttl
    first=datetime.min.replace(tzinfo=SH)
    # Never let a repeatedly failing symbol jump ahead of an untried one.
    # A brand new day starts a new rotation even across a persistent process.
    def priority(c,kind):
        last=max(attempted.get((kind,c),first),queued_timeout.get((kind,c),first))
        if last is None or last.date()!=at.date():
            last=first
        return (last,c not in unseeded)
    cal=sorted((c for c in dict.fromkeys(pool) if due(c,'cal',60)),
               key=lambda c:priority(c,'cal'))[:min(limit,60)]
    return [('cal',c) for c in cal]


def calibration_window(at,present,turn=None):
    """Latest missing end labels first. Rotate older gaps without spanning lunch."""
    gaps=sorted(missing_ranges(at,present),key=lambda g:g[0])
    if not gaps:
        return [],None
    last=gaps.pop()
    tail=last[-60:]
    if len(last)>60:
        gaps.append(last[:-60])
    old_turn,cursor=turn or (False,None)
    if old_turn and gaps:
        older=next((s for s in gaps if cursor is None or s[0]>cursor),gaps[0])
        slots=older[:60]
        return slots,(False,slots[-1])
    return tail,(True,cursor)


def _live_slice(at, present, last, turn):
    """Prefer the first sweep after a five-minute close. A query can span
    isolated holes within the same session, but write only the absent labels.
    Preserve the older-hole rotation (and never request >60 or cross lunch).
    """
    slots, new_turn = calibration_window(at, present, turn)
    if not slots:
        return [], [], new_turn
    due = due_minutes(at)
    close = next((t for t in reversed(due) if t.minute%5==0), None)
    if close and (not last or last < close) and any(
            close-timedelta(minutes=i) not in present for i in range(5)):
        # Old holes can wait for the next turn; carry its cursor forward.
        end = max(t for t in due if t not in present)
        new_turn = (True, turn[1] if turn else None)
    else:
        end = slots[-1]
    span = [t for t in due if end-timedelta(minutes=60)<t<=end]
    missing = [t for t in span if t not in present]
    return [t for t in span if t>=missing[0]], missing, new_turn


def _pending_order(jobs, present, due):
    """Catch up an overdue closed bar before requesting a still-forming bar.

    Preserve plan()'s time rotation within each class. Never add calls, bypass
    per-symbol cooldown, or let a persistent hole starve the queue on later rounds.
    """
    closed = max((t for t in due if t.minute % 5 == 0), default=None)
    if not closed:
        return jobs
    window = {closed-timedelta(minutes=i) for i in range(5)}
    def priority(job):
        kind, code = job
        last = attempted.get((kind,code))
        return not (window - present[code] and (not last or last < closed))
    return sorted(jobs,key=priority)


async def _persist(kind,code,api,day,slots,response,at,stamp):
    """Store the repaired native minutes of one requested slice."""
    rows=repair_rows(code,api,response.get("data"),at,slots)
    await save_minutes(code,at,rows)
    from app.services.merge_sources import publish_native
    await publish_native(code,day,rows,at)
    left=sorted(set(slots)-{quote_time(r["minute"]) for r in rows})
    if left:
        reason=(f"{api} missing {len(left)} requested minute(s), first={left[0]:%H:%M}"
                if rows else f"{api} missing requested minute range")
        await record_gap("calibration_1m",f"{day}:{code}:{left[0]:%H:%M}",reason,attempted_at=stamp)


def repair_session(at):
    """Only confirmed session ends, clear of the next open and evening import."""
    return at.weekday()<5 and (time(11,31)<=at.time()<time(12,45)
                              or time(15,1)<=at.time()<time(15,25))


async def collect(now, *, settle=False):
    calendar=await stored_calendar()
    day=now.date().isoformat()
    in_window=repair_session if settle else session
    if day not in calendar or not in_window(now):
        return
    pool,_=await candidates(now,max((d for d in calendar if d<day),default=None))
    pool=list(dict.fromkeys(pool))[:60]
    # Settle fills only missing native candles; nothing is extrapolated during a break.
    if not settle:
        await seed_local(day,pool,now)
    await restore_partitions(day,pool,now)
    if next_remote and datetime.now(SH)<next_remote:
        return
    cal_rows=await read_minutes(pool,day,datetime.now(SH))
    due=set(due_minutes(now))
    present={c:{quote_time(r["t"]) for r in cal_rows.get(c,())} for c in pool}
    pending=[c for c in pool if due-present[c]]
    jobs=plan(pending,[],now,limit=60,unseeded={c for c in pending if not present[c]})
    if not settle:
        jobs=_pending_order(jobs,present,due)
    minutes=deque(c for kind,c in jobs if kind=='cal')
    # The scheduler owns exactly one collect task. Reserve a rolling-window
    # permit before yielding so no quota is overspent.
    reserved=set()
    end=now.replace(hour=11 if now.hour<12 else 15,minute=30 if now.hour<12 else 0,second=0,microsecond=0)
    deadline=now+timedelta(seconds=60)
    if not settle:
        deadline=min(end,deadline)

    async def request(kind,code,stamp):
        global next_remote
        key=kind,code
        api="kline_vip_history"
        last=attempted.get(key)
        turn=window_turns.get(code) if last and last.date()==now.date() else None
        if settle:
            slots,new_turn=calibration_window(stamp,present[code],turn)
            query=slots
        else:
            query,slots,new_turn=_live_slice(stamp,present[code],last,turn)
        if not slots:
            return
        params=minute_request(code,api,query)
        if circuit.get(api,stamp)>stamp:
            return
        reserved.add(key)
        def mark():
            started=datetime.now(SH)
            reserved.discard(key)
            queued_timeout.pop(key,None)
            recent_starts.append(started)
            attempted[key]=started
            if slots:
                window_turns[code]=new_turn
        try:
            # Bound both local queuing and transport so a stalled request
            # cannot hold the lane past this collect round.
            async with asyncio.timeout(min(13,(deadline-stamp).total_seconds())):
                response=await liangmai.chart_request(api,params,timeout=10,on_attempt=mark,priority="calibration")
        except asyncio.TimeoutError:
            if key in reserved:
                # Timed out before any wire permit. Rotate, without claiming
                # a physical start or an upstream failure.
                queued_timeout[key]=datetime.now(SH)
                return
            response=dict(ok=False,code="timeout",_meta={"remoteCalls":int(key not in reserved)})
        finally:
            reserved.discard(key)
        at=datetime.now(SH)
        if response.get("ok"):
            failures[api]=0
            await _persist(kind,code,api,day,slots,response,at,stamp)
            return
        error=str(response.get("code"))
        meta=response.get("_meta") or {}
        if error in ("401","403","429","60036","token_missing"):
            retry=number(meta.get("retryAfterSeconds")) or 60
            until=at+timedelta(seconds=max(3600 if error in ("401","403","token_missing") else 1,retry))
            next_remote=max(next_remote or until,until)
            log.warning('Minute calibration paused code=%s attempts=%s until=%s',
                        error,meta.get("remoteCalls",0),next_remote.isoformat())
        elif not meta.get("remoteCalls", 0):
            # Local refusals did not reach the provider. Stop this turn, but
            # do not count three local errors as a three-minute upstream outage.
            queued_timeout[key]=at
            minutes.clear()
            log.warning('Minute calibration deferred before transport, resuming on next tick')
        else:
            failures[api]=failures.get(api,0)+1
            if failures[api]>=3:
                circuit[api]=at+timedelta(minutes=3)
                failures[api]=0
                log.warning('Minute calibration circuit open until=%s',circuit[api].isoformat())
        if meta.get("remoteCalls",0) and slots:
            await record_gap("calibration_1m",f"{day}:{code}:{slots[0]:%H:%M}",
                             f"{api} returned {error}",backfillable=True,attempted_at=stamp)

    async def worker():
        while minutes:
            stamp=datetime.now(SH)
            if not in_window(stamp) or stamp.date()!=now.date() or stamp>=deadline or (next_remote and stamp<next_remote):
                return
            while recent_starts and (stamp-recent_starts[0]).total_seconds()>=60:
                recent_starts.popleft()
            if len(recent_starts)+len(reserved)>=60:
                return
            kind,code='cal',minutes.popleft()
            await request(kind,code,stamp)

    # A fast reply, a denial, or a settle run stays serial. During a slow
    # live sweep use at most the two existing calibration wire slots. Both
    # workers pop distinct codes and reserve from the same rolling 60 permits.
    if settle or len(minutes)<2:
        await worker()
    else:
        async with asyncio.TaskGroup() as group:
            lead = group.create_task(worker())
            await asyncio.wait({lead},timeout=SLOW_SWEEP_SECONDS)
            if not lead.done() and minutes and recent_starts and recent_starts[-1]>=now:
                group.create_task(worker())


def trigger(now):
    global TASK
    if session(now) and (TASK is None or TASK.done()):
        TASK=asyncio.create_task(_run(now),name="candidate-minute-calibration")


async def _run(now):
    try:
        await collect(now)
    except Exception as exc:
        log.error("Candidate calibration failed (%s)",type(exc).__name__)


async def stop():
    if TASK and not TASK.done():
        TASK.cancel()
        await asyncio.gather(TASK,return_exceptions=True)


async def latest_pulses(day,asof):
    """Decision-side evidence, restricted to receipts available by that exact input cutoff."""
    cutoff=min(quote_time(asof),datetime.now(SH))
    if cutoff.date()!=day:
        raise ValueError("大单证据日期与本轮观察时点不一致")
    async with engine.connect() as conn:
        rows=(await conn.execute(text("""SELECT DISTINCT ON(code) code,at,observed_at,source_at,big_buy,big_sell,net,
           quality,reason,source_api,trades FROM wb_tick_pulse WHERE trade_date=:day AND observed_at<=:at AND at<=:at
           ORDER BY code,at DESC,observed_at DESC"""),dict(day=day,at=cutoff))).mappings().all()
    items=[]
    for row in rows:
        item=dict(row)
        stale=(cutoff-item["at"]).total_seconds()>240
        item["status"]="stale" if stale else item["quality"]
        item["age_seconds"]=round((cutoff-item["at"]).total_seconds())
        if stale:
            item["reason"]="上次逐笔证据早于本轮四分钟"
        elif item["quality"]!="verified":
            item["reason"]={
              "three complete native minutes and matching tick units required":"三分钟的成交额或数量单位尚未核实",
              "unknown side on a large trade":"百万元成交的买卖方向缺失",
              "no dated ticks in the requested three-minute window":"逐笔源时间没有覆盖本轮三分钟",
              "tick symbol mismatch":"逐笔证券代码不一致","unsupported tick time":"逐笔时间格式异常",
              "invalid tick price or quantity":"逐笔价格或数量异常","tick comes from the future":"逐笔时间晚于收件"}.get(item["reason"],item["reason"])
        items.append(item)
    return dict(day=day,asof=cutoff,status="ready" if items else "missing",items=items,
                reason=None if items else "本轮之前没有大单脉冲收件")
