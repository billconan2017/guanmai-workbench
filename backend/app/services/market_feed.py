"""A shared, paced full-market refresh independent of candidate/position processing."""
import asyncio
import json
import logging
import math
import os
import time
from pathlib import Path
from datetime import date, datetime, time as clock_time, timedelta
from sqlalchemy import text
from app.database import engine
from app.liangmai.parsing import number
from app.liangmai.snapshot_circuit import market_sample, market_stamp
from app.liangmai.sampling_window import (
    OPENING_SECONDS, ROUND_SECONDS, STANDBY_MIN_SECONDS, sampling_window, safe_transport_code,
)
from app.services.data_evidence import SH,quote_time,source_after
from app.services.market_session import stored_calendar
from app.services import market_minute_store, market_minute_archive, quote_calibrate
from app.services.session_hot import hot, market_rows

_lock=asyncio.Lock()
_task=None
_next=0.0
_last=None
_previous_watermarks={}


def _trace(day, details, receipt_id):
    """The legacy receipt dates the last transport. Preserve both starts here."""
    root = Path(os.getenv('GUANMAI_HEALTH_ROOT', Path.home()/'.local/share/guanmai/health'))
    path = root / 'sampling' / (date.fromisoformat(day).isoformat()+'.jsonl')
    path.parent.mkdir(exist_ok=True,parents=True,mode=0o700)
    event = {k:details.get(k) for k in ('api','started_at','standby_at','finished_at',
            'transports','elapsed_ms','primary_error','error','standby_skipped',
            'queue_ms','watermark','fresh_codes','http')}
    for key in ('first_api','source_api'):
        value = details.get(key)
        if value in ('market_snapshot_all','market_quote_all'):
            event[key] = value
    event['receipt_id'] = receipt_id
    # Only wire metadata, never a request, URL, payload or exception string.
    for field in ('primary_error','error','standby_skipped'):
        event[field]=safe_transport_code(event[field])
    with open(path,'a',encoding='utf-8',opener=lambda p,f:os.open(p,f,0o600)) as log:
        log.write(json.dumps(event, separators=(',',':'))+'\n')


def _opening_delay(now):
    # The source often trails the wire start by 10-16 s. A request on the
    # minute boundary can spend the only opening slot on the previous minute
    # (or on the lunch tape). Keep source timestamps and freshness rules intact.
    if now.weekday() < 5 and ((now.hour==9 and now.minute>=30) or
                             (now.hour==13 and now.minute==0)):
        return max(0.,20-now.second-now.microsecond/1e6)
    return 0.


def _next_opening_slot(attempt):
    if attempt and attempt.hour==9 and attempt.minute>=30 and attempt.weekday()<5:
        return attempt.replace(second=20,microsecond=0)+timedelta(minutes=1)
    return None


def _tape_stamp(payload, now):
    """Latest source stamp of a packet, including a post-close closing tape.

    The intraday watermark excludes stamps outside the exchange session. After
    the close the provider stamps its final tape past 15:00, so that tape is
    dated by its own latest stamp instead of looking like it has none.
    """
    sample = market_sample(payload, now)
    return sample.watermark or sample.outside_at


def _success_wait(meta, now):
    """Pace successive live rounds from the successful physical send.

    A primary and its one serial standby remain in the same round. A :47
    send finishing at :20 must not immediately start a new full-market poll.
    """
    sent=quote_time(meta.get('providerAttemptedAt') or meta.get('roundStartedAt'))
    if not sent or sent>now or sent.date()!=now.date():
        return 0
    return max(0.,60-(now-sent).total_seconds())


async def latest(day):
    async with engine.connect() as conn:
        row=(await conn.execute(text("SELECT status,payload,fetched_at FROM wb_evidence WHERE trade_date=:d AND api='market_snapshot_all'"),{'d':day})).mappings().first()
    return dict(row) if row else {}


async def previous_success(day):
    """Only its genuine original timestamp and count can be displayed across sessions."""
    async with engine.connect() as conn:
        candidates = (await conn.execute(text("""SELECT trade_date,fetched_at,row_count FROM wb_evidence
            WHERE api='market_snapshot_all' AND trade_date<=:day AND row_count>0
            AND status IN ('ready','local') ORDER BY trade_date DESC"""),{'day':day})).all()
        for prior,fetched,count in candidates:
            key=(prior,fetched)
            if key not in _previous_watermarks:
                payload=await conn.scalar(text("""SELECT payload FROM wb_evidence WHERE api='market_snapshot_all'
                    AND trade_date=:day AND fetched_at=:fetched"""),{'day':prior,'fetched':fetched})
                # Verify the exchange day even if the packet was imported later.
                end=datetime.combine(date.fromisoformat(prior),clock_time.max,SH)
                stamp=await asyncio.to_thread(market_stamp,payload,min(end,fetched.astimezone(SH)))
                original_at=fetched
                if not stamp:
                    # The final vendor poll can carry post-close timestamps. Look
                    # for the last actual session packet, keeping its receipt time.
                    stream=await conn.stream(text("""SELECT payload,fetched_at,row_count
                        FROM wb_evidence_history WHERE trade_date=:day AND api='market_snapshot_all'
                        AND status='ready' AND fetched_at<=:fetched ORDER BY fetched_at DESC,id DESC""")
                        .execution_options(yield_per=1),{'day':prior,'fetched':fetched})
                    try:
                        async for packet,received,rows in stream:
                            stamp=await asyncio.to_thread(market_stamp,packet,min(end,received.astimezone(SH)))
                            if stamp:
                                count,original_at=rows,received
                                break
                    finally:
                        await stream.close()
                if len(_previous_watermarks)>=32:
                    _previous_watermarks.pop(next(iter(_previous_watermarks)))
                _previous_watermarks[key]=(stamp,count,original_at)
            stamp,count,original_at=_previous_watermarks[key]
            if stamp:
                return dict(rows=count,source_at=stamp.isoformat(),source_day=prior,fetched_at=original_at)
    return {}


async def retained(day):
    """Read-only display provenance. A retained packet never becomes today's market evidence."""
    stored = await latest(day)
    payload = stored.get('payload') if stored.get('status') in ('ready','local') else None
    end = datetime.combine(date.fromisoformat(day),clock_time.max,SH)
    observed = quote_time(stored.get('fetched_at')) or datetime.now(SH)
    stamp = await asyncio.to_thread(market_stamp,payload,min(observed,end)) if payload else None
    saved = (dict(rows=len(payload), source_at=stamp.isoformat(), source_day=day, fetched_at=stored.get('fetched_at'))
             if stamp else await previous_success(day))
    return {'api':'market_snapshot_all','status':'local' if saved else 'missing','stale':True,
            'fresh_n':0,'rows':0,'source_at':None,'source_day':None,'fetched_at':None,
            'message':'全市场行情等待恢复探测',**saved}


def describe_status(coverage, circuit):
    """Describe remote failures and actual local quote provenance without altering account gates."""
    now = quote_time(coverage['as_of'])
    source = quote_time(coverage.get('source_at'))
    invalid = bool(source and (not now or source_after(source,now)))
    if invalid:
        circuit = {**circuit,'error_code':'source_future'}
    age = max(0, int((now-source).total_seconds())) if source and not invalid else None
    if coverage['status'] in ('closed','archive'):
        phase = 'closed'
    elif invalid or circuit['failures'] or (source and (age>120 or coverage['status']=='stale')):
        phase = 'stale'
    elif source is None or coverage['status']=='missing':
        phase = 'missing'
    else:
        phase = 'live'
    return {**circuit, 'phase':phase,'stale':phase=='stale', 'as_of':coverage['as_of'],
            'source_day':source.date().isoformat() if source else None,
            'source_at':source.isoformat() if source else None, 'age_seconds':age,
            'fresh_n':0 if invalid else coverage.get('fresh_n'),'universe_n':coverage.get('universe_n')}


def rolling_status(now):
    """Display-only coverage. A rolling cohort is never the market gate."""
    root = Path(os.getenv('GUANMAI_HEALTH_ROOT', Path.home()/'.local/share/guanmai/health'))
    missing = dict(active=False, source='market_quote_multi', fresh_n=0)
    try:
        d = json.loads((root/'rolling_quotes.json').read_bytes())
        stamp = quote_time(d.get('at'))
        if not stamp or stamp.date()!=now.date() or not 0 <= (now-stamp).total_seconds() <= 30:
            return missing
        active = d.get('active') is True and _wait_seconds(now,0,0) is not None
        return dict(source='market_quote_multi', active=active, at=stamp.isoformat(),
                    **{k:max(0,int(d.get(k,0))) for k in (
                        'fresh_n','same_minute_n','pool_n','calls_60s','failed_60s','partial_60s','universe_n','received_today')})
    except (OSError, AttributeError, TypeError, ValueError, OverflowError):
        return missing


async def status():
    from app.services.workbench import liangmai
    from app.services.market_minute_coverage import latest_coverage
    target=datetime.now(SH).date().isoformat()
    coverage = await latest_coverage(target)
    state = describe_status(coverage, liangmai.snapshot_circuit.status())
    state['rolling_quotes'] = await asyncio.to_thread(rolling_status,datetime.now(SH))
    if state['failures'] and state['source_at'] is None:
        saved=await retained(target)
        stamp=quote_time(saved['source_at'])
        if stamp:
            state.update(source_at=saved['source_at'],source_day=saved['source_day'],fresh_n=0,
                         age_seconds=max(0,int((quote_time(coverage['as_of'])-stamp).total_seconds())),
                         stale=True)
    # The provider's own Retry-After and our ordinary snapshot slot also apply to a manual retry.
    remaining = max(0, liangmai.snapshot_eligible_at('market_snapshot_all')-time.monotonic(),
                    _next-time.monotonic())
    if remaining>state['retry_after_seconds']:
        state['retry_after_seconds'] = math.ceil(remaining)
        state['next_probe_at'] = (datetime.now(SH)+timedelta(seconds=remaining)).isoformat()
    state['sampling'] = dict(opening_start_second=20,opening_primaries_per_minute=1,primaries_per_minute=1,
        minimum_interval=liangmai.settings.liangmai_snapshot_cooldown,
        success_interval_seconds=60,
        opening_budget_seconds=OPENING_SECONDS, round_budget_seconds=ROUND_SECONDS,
        standby_min_seconds=STANDBY_MIN_SECONDS,
        last_round=getattr(liangmai,'last_snapshot_round',None))
    return state


async def retry():
    """Only queue one eligible probe. This endpoint never waits for the upstream."""
    global _task
    state = await status()
    if state['phase']=='closed' or _wait_seconds(datetime.now(SH),0,0) is None:
        result = 'closed'
    elif state['retry_after_seconds']:
        result = 'cooldown'
    elif state['inflight'] or (_task is not None and not _task.done()):
        result = 'inflight'
    else:
        result = 'scheduled'
        _task = asyncio.create_task(_scheduled(datetime.now(SH).date().isoformat()))
    return {**state, 'retry_status':result}


def _wait_seconds(now, deadline, clock):
    if now.weekday() >= 5:
        return None
    hm = now.strftime('%H:%M')
    if '09:30' <= hm < '11:30':
        end = now.replace(hour=11,minute=30,second=0,microsecond=0)
    elif '13:00' <= hm < '15:00':
        end = now.replace(hour=15,minute=0,second=0,microsecond=0)
    else:
        return None
    delay = max(0.0,deadline-clock)
    return delay if delay < (end-now).total_seconds() else None


async def refresh(day, *, scheduled=False, live_only=False):
    from app.services import workbench as wb
    global _last,_next
    circuit=getattr(wb.liangmai,'snapshot_circuit',None)
    if circuit:
        state=circuit.status()
        if state['failures']>=2 and (state['inflight'] or state['retry_after_seconds']):
            return await retained(day)
    async with _lock:
        now=datetime.now(SH)
        window=sampling_window(now) if day==now.date().isoformat() else None
        if scheduled and window is None:
            return None
        # A five-minute live job can wait on other requests through recess.
        # Do not start another market round, or interfere with EOD collection.
        if window is None and (live_only or (day==now.date().isoformat() and '11:30'<=now.strftime('%H:%M')<'13:00')):
            return await retained(day)
        if _last and _last[0]==day and time.monotonic()<_next:
            return _last[1]
        if day==now.date().isoformat() and (wait:=_opening_delay(now)):
            _next=max(_next,time.monotonic()+wait)
            return await retained(day)
        started_at=now
        started=time.monotonic()
        cooldown=wb.liangmai.settings.liangmai_snapshot_cooldown
        previous_deadline=_next
        _next=started+cooldown  # also pace transport or persistence exceptions
        api='market_snapshot_all'  # The gateway owns the serial standby and one round lease.
        response=await wb.liangmai.call(api,{},ttl=0,deadline=window)
        meta=response.get('_meta',{})
        if response.get('code')=='snapshot_cooldown':
            return await retained(day)
        throttled=str(response.get('code')) in {'429','60036'}
        if throttled and meta.get('remoteCalls')==0:
            _next=previous_deadline  # local permit denied; no new upstream slot began
        retry=number(meta.get('retryAfterSeconds')) or 0
        # A 30s HTTP 502 without Retry-After must not add a full slot after the response.
        # Wait until the original slot + cooldown, or a real server/limiter deadline.
        gateway=wb.liangmai.snapshot_eligible_at(api)
        if circuit and circuit.status()['failures'] and not throttled:
            _next = gateway
        else:
            _next=max(_next,gateway)
        if throttled or meta.get('retryAfterSource')=='provider':
            _next=max(_next,time.monotonic()+max(0,retry))
        now=datetime.now(SH)
        if window and response.get('ok') and not meta.get('dataMissing'):
            _next=max(_next,time.monotonic()+_success_wait(meta,now))
        first=quote_time(meta.get('roundStartedAt') or meta.get('providerAttemptedAt'))
        slot=_next_opening_slot(first)
        if slot and now<slot:
            _next=max(_next,time.monotonic()+(slot-now).total_seconds())
        if not first and (meta.get('budgetScope') in ('opening_snapshot_minute','gateway_minute')
                          or (response.get('code')=='deadline_exceeded' and meta.get('remoteCalls')==0)):
            # A denied local permit is not a failed upstream receipt. No
            # current evidence, source timestamp or circuit state to update.
            return await retained(day)
        gap_code='empty_snapshot' if meta.get('dataMissing') and response.get('ok') else None
        if response.get('ok') and day==now.date().isoformat():
            previous=await latest(day)
            before=await asyncio.to_thread(_tape_stamp,previous.get('payload'),now)
            after=(quote_time(meta.get('sampleWatermark')) or quote_time(meta.get('sampleOutsideAt'))
                   or await asyncio.to_thread(_tape_stamp,response.get('data'),now))
            hm=now.strftime('%H:%M')
            active='09:30'<=hm<'11:30' or '13:00'<=hm<'15:00'
            if active and after and (now-after).total_seconds()>120:
                gap_code='source_stale'
            if before and gap_code=='source_stale':
                response={**response,'ok':False,'code':'source_stale','msg':'源行情超过120秒，保留原时间'}
            elif before and (not after or after<before):
                response={**response,'ok':False,'code':'source_regressed','msg':'覆盖不足或源时间倒退，保留上次快照'}
        if not response.get('ok'):
            gap_code=response.get('code') or 'upstream_error'
        attempted=quote_time(meta.get('providerAttemptedAt'))
        if attempted is None and (number(meta.get('remoteCalls')) or 0)>0:
            attempted=started_at
        if gap_code and attempted and attempted.date().isoformat()==day and _wait_seconds(attempted,0,0) is not None:
            market_minute_store.submit_upstream_gap(attempted,gap_code,calendar_checked=scheduled)
        item=await wb.save_evidence('market_snapshot_all',day,response)
        if day==now.date().isoformat() and not item.get('duplicate_receipt'):
            receipt_id=item.get('receipt_id')
            if receipt_id is not None:
                # The durable header is committed; the worker re-reads the original packet
                # and catches up pending receipts in order, including after a restart.
                market_minute_store.submit(day,None,now,receipt_id)
            elif response.get('ok') and not meta.get('dataMissing'):
                market_minute_store.submit(day,response.get('data'),now)
            if response.get('ok') and not meta.get('dataMissing'):
                market_minute_archive.trigger(day)
            # Do not change minute receipts, circuit state or trading inputs.
            # Only publish a dated, accepted session snapshot to viewers.
            if window and hot.valid(day):
                try:
                    quotes = (await asyncio.to_thread(market_rows,response.get('data'),now)
                              if not gap_code and response.get('ok') else {})
                    hot.publish(day,quotes,meta.get('sourceApi') or api)
                except Exception as exc:
                    logging.getLogger(__name__).warning('热层更新失败 (%s)',type(exc).__name__)
            if receipt_id is not None and meta.get('snapshotRound'):
                try:
                    await asyncio.to_thread(_trace,day,meta['snapshotRound'],receipt_id)
                except OSError:
                    logging.getLogger(__name__).warning('全市场诊断日志不可写，收件号 %s 已保存', receipt_id)
        _last=(day,item)
        return item


async def _scheduled(day, *, continuous=False):
    from app.services.workbench import liangmai
    try:
        if day not in await stored_calendar():
            return
        # The external clock ticks every 15s. Arriving a few milliseconds before
        # the next permit must not turn this into another 15s of idle time.
        # Re-read the deadline on wake: a concurrent foreground request or a 429
        # may have moved it. At most one sleeper exists, and never over a break.
        while True:
            now=datetime.now(SH)
            clock=time.monotonic()
            deadline=max(_next,liangmai.snapshot_eligible_at('market_snapshot_all'),clock+_opening_delay(now))
            delay=_wait_seconds(now,deadline,clock)
            if delay is None or now.date().isoformat()!=day:
                return
            if delay==0:
                result=await refresh(day,scheduled=True)
                if not continuous or result is None:
                    return
                # The 15-second systemd tick is a watchdog. After a slow
                # response, resume at the actual next permit, not one tick later.
                # An empty/denied response must never create a busy loop.
                if _next <= time.monotonic():
                    await asyncio.sleep(1)
                continue
            await asyncio.sleep(delay)
    except Exception as exc:
        logging.getLogger(__name__).error('Market snapshot refresh failed: %s',type(exc).__name__)


def trigger(now):
    global _task
    from app.services import minute_continuity
    minute_continuity.trigger(now)
    quote_calibrate.trigger(now)
    if _wait_seconds(now,_next,time.monotonic()) is not None and (_task is None or _task.done()):
        _task=asyncio.create_task(_scheduled(now.date().isoformat(),continuous=True))


async def stop():
    if _task and not _task.done():
        _task.cancel()
        await asyncio.gather(_task,return_exceptions=True)
    from app.services import minute_continuity
    await minute_continuity.stop()
    await quote_calibrate.stop()
    await market_minute_store.stop()
    await market_minute_archive.stop()
    hot.clear()
