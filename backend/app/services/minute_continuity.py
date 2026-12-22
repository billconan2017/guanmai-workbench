"""Carry observations forward without minting a new source timestamp or cumulative volume."""
import asyncio
from datetime import datetime,timedelta
import logging
from sqlalchemy import text
from app.database import engine
from app.services.data_evidence import SH
from app.services.market_minute_store import DAY_LOCK
from app.services.market_session import stored_calendar

_job = None
_last = None
log = logging.getLogger(__name__)


async def materialize(first, last, observed, *, native=False):
    day=first.date()
    if last.date()!=day or last>observed or day.isoformat() not in await stored_calendar():
        return
    from app.services.market_minute_archive import archive_path
    async with engine.begin() as conn:
        await conn.execute(DAY_LOCK,{'lock_day':int(day.strftime('%Y%m%d'))})
        if archive_path(day).exists():
            return
        params=dict(day=day,first=first,last=last,observed=observed)
        if native:
            # The native closing timestamp labels the preceding trading minute. Never
            # insert its per-bar volume into snapshot cumulative-volume columns.
            await conn.execute(text("""INSERT INTO wb_market_minute AS m
                (trade_date,minute,code,open,high,low,price,source_at,batch_id,quality,first_source_at,first_seen_at,observed_at)
                SELECT DISTINCT ON(code,minute) trade_date,minute-interval '1 minute',code,open,high,low,price,
                minute,'native@'||to_char(minute AT TIME ZONE 'Asia/Shanghai','HH24MI'),'backfill',minute,observed_at,observed_at
                FROM wb_market_minute_calibration WHERE trade_date=:day AND minute-interval '1 minute' BETWEEN :first AND :last
                AND observed_at<=:observed ORDER BY code,minute,observed_at DESC
                ON CONFLICT(trade_date,minute,code) DO UPDATE SET open=excluded.open,high=excluded.high,
                low=excluded.low,price=excluded.price,volume=NULL,amount=NULL,prev_close=NULL,pct=NULL,
                source_at=excluded.source_at,first_source_at=excluded.first_source_at,first_seen_at=excluded.first_seen_at,
                observed_at=excluded.observed_at,quality='backfill',batch_id=excluded.batch_id
                WHERE m.quality='repeat' OR (m.quality='backfill' AND excluded.observed_at>m.observed_at)"""),params)
        await conn.execute(text("""WITH ordered AS (
            SELECT code,minute,source_at,price,prev_close,pct,volume,amount,observed_at,
                   lead(minute) OVER(PARTITION BY code ORDER BY minute) AS following
              FROM wb_market_minute WHERE trade_date=:day AND quality='ok' AND minute<=:last AND observed_at<=:observed
            ), spread AS (
              SELECT o.*, slot FROM ordered o CROSS JOIN LATERAL generate_series(
                greatest(o.minute+interval '1 minute',CAST(:first AS timestamptz),date_trunc('minute',o.observed_at)),
                least(coalesce(following-interval '1 minute',CAST(:last AS timestamptz)),CAST(:last AS timestamptz)),
                interval '1 minute') slot
            ) INSERT INTO wb_market_minute (trade_date,minute,code,open,high,low,price,prev_close,pct,volume,amount,
                source_at,batch_id,quality,first_source_at,first_seen_at,observed_at)
              SELECT :day,slot,code,price,price,price,price,prev_close,pct,volume,amount,source_at,
                'repeat@'||to_char(slot AT TIME ZONE 'Asia/Shanghai','HH24MI'),'repeat',source_at,:observed,:observed
              FROM spread WHERE (slot AT TIME ZONE 'Asia/Shanghai')::time < time '11:30' AND
                 (slot AT TIME ZONE 'Asia/Shanghai')::time >= time '09:30' OR
                 (slot AT TIME ZONE 'Asia/Shanghai')::time >= time '13:00' AND
                 (slot AT TIME ZONE 'Asia/Shanghai')::time < time '15:00'
              ON CONFLICT DO NOTHING"""),params)


async def _write(minute,observed):
    try:
        await materialize(minute,minute,observed)
    except Exception:
        log.exception("Could not materialize minute %s",minute)


def trigger(now):
    global _last,_job
    # Complete the previous minute, including the last minute of each session.
    minute=now.astimezone(SH).replace(second=0,microsecond=0)-timedelta(minutes=1)
    hm=minute.strftime('%H:%M')
    if minute.weekday()>=5 or not ('09:30'<=hm<'11:30' or '13:00'<=hm<'15:00'):
        return
    if minute!=_last and (_job is None or _job.done()):
        _last=minute
        _job=asyncio.create_task(_write(minute,now))


async def stop():
    if _job and not _job.done():
        await _job
