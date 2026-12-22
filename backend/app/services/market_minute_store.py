"""Minute samples. Liangmai supports receipt replay, Youzi supplies live observations only."""
import asyncio
import json
from collections import deque
from datetime import date, datetime
import logging
import re

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number, snapshot_records
from app.liangmai.snapshot_circuit import in_source_session
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar

log = logging.getLogger(__name__)
# Serialize each date's writes against its archive, not against chart readers.
DAY_LOCK = text('SELECT pg_advisory_xact_lock(1296911956, CAST(:lock_day AS integer))')
PRICE_FIELDS = ('price', 'prev_close', 'pct', 'volume', 'amount', 'quality')
# The last quote sets the close and cumulative counters. Earlier samples only amend
# the open and range. A later poll carrying identical data never advances observed_at.
_last = '(EXCLUDED.source_at > m.source_at OR (EXCLUDED.source_at = m.source_at AND EXCLUDED.observed_at >= m.observed_at))'
_close_changed = '(EXCLUDED.price,EXCLUDED.prev_close,EXCLUDED.pct,EXCLUDED.volume,EXCLUDED.amount,EXCLUDED.quality) IS DISTINCT FROM (m.price,m.prev_close,m.pct,m.volume,m.amount,m.quality)'
_UPSERT = text("""
    INSERT INTO wb_market_minute AS m
    (trade_date,minute,code,open,high,low,price,prev_close,pct,volume,amount,source_at,
     batch_id,quality,first_source_at,first_seen_at,observed_at)
    SELECT :day,r.minute,r.code,r.open,r.high,r.low,r.price,r.prev_close,r.pct,r.volume,r.amount,
           r.source_at,:batch,r.quality,r.first_source_at,:observed,:observed
    FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(
        minute timestamptz,code text,open numeric,high numeric,low numeric,price numeric,
        prev_close numeric,pct numeric,volume numeric,amount numeric,source_at timestamptz,
        quality text,first_source_at timestamptz)
    ON CONFLICT (trade_date,minute,code) DO UPDATE SET
    open = CASE WHEN EXCLUDED.first_source_at < m.first_source_at AND EXCLUDED.open IS NOT NULL
                THEN EXCLUDED.open ELSE coalesce(m.open,EXCLUDED.open) END,
    first_source_at = CASE WHEN m.open IS NULL AND EXCLUDED.open IS NOT NULL THEN EXCLUDED.first_source_at
                           WHEN m.open IS NOT NULL AND EXCLUDED.open IS NULL THEN m.first_source_at
                           ELSE least(m.first_source_at,EXCLUDED.first_source_at) END,
    first_seen_at = least(m.first_seen_at,EXCLUDED.first_seen_at),
    high = greatest(m.high,EXCLUDED.high), low = least(m.low,EXCLUDED.low),
    source_at = greatest(m.source_at,EXCLUDED.source_at),
    observed_at = greatest(m.observed_at,EXCLUDED.observed_at),
    """ + ', '.join(f'{k} = CASE WHEN {_last} THEN EXCLUDED.{k} ELSE m.{k} END'
                    for k in (*PRICE_FIELDS,'batch_id')) + """
    WHERE m.quality NOT IN ('repeat','backfill')
    AND (EXCLUDED.batch_id NOT LIKE 'yz:%' OR
         (EXCLUDED.source_at > m.source_at AND
          (m.batch_id LIKE 'yz:%' OR
           (m.prev_close > 0 AND EXCLUDED.prev_close = m.prev_close
            AND (m.amount IS NULL OR EXCLUDED.amount >= m.amount)))))
    AND (m.batch_id NOT LIKE 'yz:%' OR EXCLUDED.quality='ok')
    AND NOT (m.quality='ok' AND EXCLUDED.source_at=m.source_at AND EXCLUDED.first_source_at>=m.first_source_at)
    AND ((EXCLUDED.first_source_at < m.first_source_at AND (EXCLUDED.open IS NOT NULL OR m.open IS NULL))
       OR EXCLUDED.first_seen_at < m.first_seen_at
       OR (EXCLUDED.open IS NOT NULL AND m.open IS NULL)
       OR EXCLUDED.high > m.high OR EXCLUDED.low < m.low OR EXCLUDED.source_at > m.source_at
       OR (""" + _last + ' AND ' + _close_changed + '))')


def snapshot_rows(day: date, payload, observed_at: datetime):
    """Keep per-code exchange time; volume/amount are cumulative, provider-native values with no scaling.
    OHLC describes sampled prices within this minute. Daily o/h/l are never minute bars.
    """
    if observed_at.tzinfo is None:
        raise ValueError('observed_at must carry its time zone')
    samples = {}
    accepted_stamps = set()
    for item in snapshot_records(payload):
        stamp = quote_time(item.get('t'))
        if stamp is None or stamp.date() != day or stamp > observed_at:
            continue
        if not in_source_session(stamp):
            continue
        minute = stamp.replace(second=0, microsecond=0).isoformat()
        code = item['code']
        at = stamp.isoformat()
        if (code,at) in accepted_stamps:
            continue
        p = number(item.get('p'))
        price = p if p is not None and p > 0 else None
        volume, amount = number(item.get('v')), number(item.get('cje'))
        pct, base = number(item.get('pc')), number(item.get('yc'))
        valid = price is not None and pct is not None and volume is not None and volume > 0
        if valid:
            accepted_stamps.add((code,at))
        close = dict(price=price, prev_close=base if base and base > 0 else None, pct=pct,
                     volume=volume if volume is not None and volume >= 0 else None,
                     amount=amount if amount is not None and amount >= 0 else None,
                     quality='ok' if valid else 'invalid')
        sampled_price = price if valid else None
        row = samples.get((minute,code))
        if row is None:
            samples[minute,code] = dict(code=code,minute=minute,source_at=at,first_source_at=at,
                                        open=sampled_price,high=sampled_price,low=sampled_price,**close)
            continue
        if sampled_price is not None:
            if row['open'] is None or at < row['first_source_at']:
                row['open'] = price
                row['first_source_at'] = at
            row['high'] = price if row['high'] is None else max(price,row['high'])
            row['low'] = price if row['low'] is None else min(price,row['low'])
        elif row['open'] is None:
            row['first_source_at'] = min(at,row['first_source_at'])
        if at >= row['source_at']:
            row.update(source_at=at,**close)
    return list(samples.values())


def _payload_json(day, payload, observed_at):
    rows = snapshot_rows(day,payload,observed_at)
    if not rows:
        raise ValueError('snapshot contains no same-day, timestamped session samples')
    return json.dumps(rows,separators=(',',':'),allow_nan=False)


def youzi_rows(day, payload, observed, now):
    """Accept only this live packet. Never date a row by the poll time.

    Youzi reports lots and yuan, not the day-to-date high/low of this minute.
    Use the same sampled-price projection as Liangmai, with the original counters.
    Reject replays even on the same date and never fill an older missing slot.
    """
    from app.liangmai.bar_units import snapshot_lots
    if (observed.tzinfo is None or now.tzinfo is None or observed.astimezone(SH).date()!=day
            or now.astimezone(SH).date()!=day or not 0 <= (now-observed).total_seconds() <= 30):
        return []
    rows=[]
    for row in payload:
        if (not isinstance(row,dict) or row.get('src')!='youzi'
                or not re.fullmatch('[0-9]{6}',str(row.get('dm','')))):
            continue
        at=quote_time(row.get('t'))
        if (not at or at.date()!=day or not 0 <= (observed-at).total_seconds() <= 90
                or (now-at.replace(second=0,microsecond=0)).total_seconds()>=120
                or not (570<=at.hour*60+at.minute<=690 or 780<=at.hour*60+at.minute<=900)):
            continue
        price,volume,amount=number(row.get('p')),number(row.get('v')),number(row.get('amt'))
        if (not price or price<=0 or not volume or volume<=0 or not amount or amount<=0
                or number(row.get('pc')) is None or snapshot_lots(price,volume,amount)!=volume):
            continue
        rows.append(dict(dm=row['dm'],t=at,p=price,v=volume,cje=amount,pc=row['pc'],yc=row.get('yc')))
    return snapshot_rows(day,rows,observed)


async def write_youzi_snapshot(day, payload, observed):
    """Project a just-committed collector response only. No HTTP, gap replay or gate writes."""
    from app.services.market_minute_archive import archive_path
    day=date.fromisoformat(day) if isinstance(day,str) else day
    now=datetime.now(SH)
    rows=await asyncio.to_thread(youzi_rows,day,payload,observed,now)
    if not rows:
        return 0
    data=await asyncio.to_thread(json.dumps,rows,separators=(',',':'),allow_nan=False)
    async with engine.begin() as conn:
        await conn.execute(DAY_LOCK,dict(lock_day=int(day.strftime('%Y%m%d'))))
        if await asyncio.to_thread(archive_path(day).exists):
            raise ValueError('partition already archived; historical SQL write refused')
        # Only invalid placeholders can be removed. A later verified sample can
        # extend the current OHLC, never a native candle or a different price base.
        await conn.execute(text("""DELETE FROM wb_market_minute m USING jsonb_to_recordset(CAST(:rows AS jsonb))
            AS r(minute timestamptz,code text) WHERE m.trade_date=:day AND m.minute=r.minute
            AND m.code=r.code AND m.quality IN ('repeat','invalid')"""),dict(day=day,rows=data))
        result=await conn.execute(_UPSERT,dict(day=day,rows=data,observed=observed,
                                  batch=observed.astimezone(SH).strftime('yz:%H%M%S')))
    return result.rowcount


def _gap_key(day, observed):
    return day.isoformat() + '/' + observed.astimezone(SH).strftime('%H:%M:%S')


async def _apply_minutes(conn,day,data,observed_at):
    # A late real receipt replaces a derived placeholder as a whole under the day lock.
    await conn.execute(text("""DELETE FROM wb_market_minute m USING jsonb_to_recordset(CAST(:rows AS jsonb))
        AS r(minute timestamptz,code text,quality text) WHERE m.trade_date=:day AND m.minute=r.minute
        AND m.code=r.code AND m.quality IN ('repeat','backfill') AND r.quality='ok'"""),dict(rows=data,day=day))
    result = await conn.execute(_UPSERT,dict(day=day,rows=data,observed=observed_at,
                                batch=observed_at.astimezone(SH).strftime('%H%M%S')))
    await conn.execute(text("DELETE FROM data_gaps WHERE dataset='market_minute' AND key=:key"),
                       {'key':_gap_key(day,observed_at)})
    return result.rowcount


async def _write_received_minutes(conn,entry,day,payload,observed):
    duplicates=(await conn.execute(text("""SELECT code,source_at FROM wb_feed_observation
         WHERE evidence_id=:id AND quality='repeat'"""),dict(id=entry.evidence_id))).all()
    seen=set(duplicates)
    def filtered():
        incoming=[r for r in snapshot_records(payload) if (r['code'],quote_time(r.get('t'))) not in seen]
        return json.dumps(snapshot_rows(day,incoming,observed),separators=(',',':'),allow_nan=False)
    data=await asyncio.to_thread(filtered)
    return await _apply_minutes(conn,day,data,observed)


async def replay_receipt(day,evidence_id):
    """Preserve received repeat labels when rebuilding a missing live partition."""
    from app.services.market_minute_archive import archive_path
    day=date.fromisoformat(day) if isinstance(day,str) else day
    repaired=await _drain_receipts(day,evidence_id)
    async with engine.begin() as conn:
        await conn.execute(DAY_LOCK, {'lock_day':int(day.strftime('%Y%m%d'))})
        if await asyncio.to_thread(archive_path(day).exists):
            raise ValueError('partition already archived; historical SQL write refused')
        entry=(await conn.execute(text("""SELECT r.evidence_id,r.observed_at,e.payload FROM wb_feed_receipt r
            JOIN wb_evidence_history e ON e.id=r.evidence_id
            WHERE r.evidence_id=:id AND r.trade_date=:day AND e.status='ready'"""),
            dict(id=evidence_id,day=day))).one()
        return repaired+await _write_received_minutes(conn,entry,day,entry.payload,entry.observed_at.astimezone(SH))


async def _drain_receipts(day,through_id):
    from app.services import feed_cadence
    from app.services.market_minute_archive import archive_path
    changed=0
    # Commit one packet at a time. A crash leaves its NULL repeat_count and
    # original evidence intact; the next receipt resumes these before newer rows.
    while True:
        async with engine.begin() as conn:
            await conn.execute(DAY_LOCK, {'lock_day': int(day.strftime('%Y%m%d'))})
            entry=(await conn.execute(text("""SELECT r.evidence_id,r.observed_at,e.status,e.payload
                FROM wb_feed_receipt r JOIN wb_evidence_history e ON r.evidence_id=e.id
                WHERE r.trade_date=:day AND r.repeat_count IS NULL AND r.evidence_id<=:end
                ORDER BY r.observed_at,r.evidence_id LIMIT 1"""),dict(day=day,end=through_id))).first()
            if not entry:return changed
            observed=entry.observed_at.astimezone(SH)
            payload=entry.payload
            if entry.status!='ready':
                payload=payload.get('source_packet') if isinstance(payload,dict) and entry.status=='error' else None
            _,_,points=await asyncio.to_thread(feed_cadence.packet_samples,payload,observed,True)
            await feed_cadence.write_points(conn,entry.evidence_id,day,points)
            if entry.status!='ready':continue
            if await asyncio.to_thread(archive_path(day).exists):
                raise ValueError('partition already archived; historical SQL write refused')
            changed+=await _write_received_minutes(conn,entry,day,payload,observed)


async def write_snapshot(day: str | date, payload, observed_at: datetime, receipt_id=None) -> int:
    if not isinstance(day,date):
        day = date.fromisoformat(day)
    if receipt_id is not None:
        return await _drain_receipts(day,receipt_id)
    data = await asyncio.to_thread(_payload_json, day, payload, observed_at)
    async with engine.begin() as conn:
        await conn.execute(DAY_LOCK, {'lock_day': int(day.strftime('%Y%m%d'))})
        from app.services.market_minute_archive import archive_path
        if await asyncio.to_thread(archive_path(day).exists):
            raise ValueError('partition already archived; historical SQL write refused')
        return await _apply_minutes(conn,day,data,observed_at)


async def record_gap(dataset, key, reason, *, backfillable=True, attempted_at=None):
    async with engine.begin() as conn:
        await conn.execute(text("""INSERT INTO data_gaps(dataset,key,reason,backfillable,next_retry,first_seen,last_try)
            VALUES (:dataset,:key,:reason,:repair,CASE WHEN :repair THEN now()+interval '5 minutes' END,
                    coalesce(CAST(:at AS timestamptz),now()),coalesce(CAST(:at AS timestamptz),now()))
            ON CONFLICT(dataset,key) DO UPDATE SET reason=EXCLUDED.reason,backfillable=EXCLUDED.backfillable,
              last_try=greatest(data_gaps.last_try,EXCLUDED.last_try), next_retry=EXCLUDED.next_retry"""),
            dict(dataset=dataset,key=key,reason=reason,repair=backfillable,at=attempted_at))


# At the configured upstream cadence this holds several minutes without blocking
# refresh(). Full successful raw responses also live in wb_evidence_history for replay.
_queue = deque()
_pending_gaps = {}
_worker = None
_recovery = None
MAX_BATCHES = 4


async def _resume_receipts():
    # A restart may occur after the final poll of a session. Recover pending
    # receipts even if there is no new traffic for that day.
    async with engine.connect() as conn:
        pending=(await conn.execute(text("""SELECT trade_date, max(evidence_id) FROM wb_feed_receipt
                 WHERE repeat_count IS NULL GROUP BY trade_date ORDER BY trade_date"""))).all()
    for day,last_id in pending:
        try:
            await _drain_receipts(day,last_id)
        except Exception:
            log.exception('Unable to resume pending market receipt %s/%d',day,last_id)


def resume_receipts():
    global _recovery
    if _recovery is None or _recovery.done():
        _recovery=asyncio.create_task(_resume_receipts(),name='recover-market-receipts')


async def _note_failure(dataset,key,reason,**options):
    log.warning('%s %s: %s',dataset,key,reason)
    try:
        await record_gap(dataset,key,reason,**options)
    except Exception:
        log.exception('Unable to register data gap for %s %s',dataset,key)


def _start_worker():
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_drain(),name='market-minute-writes')


def submit_upstream_gap(attempted_at,code,*,calendar_checked):
    # Never persist raw vendor messages, URLs or request headers.
    code = str(code)
    safe_code = code if re.fullmatch(r'[a-zA-Z0-9_-]{1,48}',code) else 'upstream_error'
    key = _gap_key(attempted_at.date(),attempted_at)
    reason = f'全市场快照 {safe_code}；本轮没有可用的当时全市场截面'
    _pending_gaps['market_snapshot_all',key] = (reason,attempted_at,calendar_checked)
    _start_worker()


async def _drain():
    while _queue or _pending_gaps:
        if _pending_gaps:
            (dataset,key),(reason,attempted,calendar_checked) = _pending_gaps.popitem()
            if dataset == 'market_snapshot_all':
                if not calendar_checked:
                    try:
                        if attempted.date().isoformat() not in await stored_calendar():
                            continue
                    except Exception as error:
                        log.warning('Cannot verify session for %s %s: %s',dataset,key,type(error).__name__)
                        continue
                await _note_failure(dataset,key,reason,backfillable=False,attempted_at=attempted)
            else:
                await _note_failure(dataset,key,reason)
        else:
            day,payload,observed,*receipt = _queue.popleft()
            try:
                await write_snapshot(day,payload,observed,*receipt)
            except Exception as error:
                await _note_failure('market_minute',_gap_key(date.fromisoformat(day),observed),
                                    f'全市场分钟批写失败 ({type(error).__name__})；可回放本地原始快照')


def submit(day,payload,observed,receipt_id=None):
    if receipt_id is not None:
        for i,queued in enumerate(_queue):
            if queued[0]==day and len(queued)==4:
                # A single high-water ID covers every pending packet of the day.
                if receipt_id>queued[3]:
                    _queue[i]=(day,None,observed,receipt_id)
                return
    if len(_queue) >= MAX_BATCHES:
        key=_gap_key(date.fromisoformat(day),observed)
        _pending_gaps['market_minute',key] = ('分钟写入队列已满；可回放本地原始快照',observed,True)
    else:
        _queue.append((day,payload,observed) if receipt_id is None else (day,payload,observed,receipt_id))
    _start_worker()


async def stop():
    if _worker is not None and not _worker.done():
        await _worker
    if _recovery is not None:
        await _recovery
