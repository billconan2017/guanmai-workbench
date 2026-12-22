"""Local display annotations for filled samples, separate from native candles."""
import asyncio
import logging
import sqlite3
from datetime import timedelta

from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH
from app.services.merge_sources import read_bars

# Explicit opt-in: show the provenance of placeholders and post-close source bars
# on top of the chart without altering candle OHLC, signal evidence or volumes.
QUERY = text("""SELECT minute, source_at, quality, price, batch_id,
    CASE WHEN quality='repeat' THEN extract(epoch FROM (minute-source_at))
         ELSE 0 END AS repeat_lag_seconds
    FROM wb_market_minute WHERE trade_date=:day AND code=:code
        AND quality IN ('repeat','backfill')
        AND observed_at<=:as_of AND minute<=:as_of
    ORDER BY minute""")


def describe(rows):
    points, holes = [], []
    run = []
    # batch_id is the source marker on wb_market_minute: both public legs store
    # left labels with the exchange close in source_at, so both use that close.
    from app.chart_feed.market_minutes import BACKFILL_SOURCES
    for row in rows:
        minute = row['minute'].astimezone(SH)
        source = row['source_at'].astimezone(SH)
        hm = minute.strftime('%H:%M')
        if not ('09:30' <= hm < '11:30' or '13:00' <= hm < '15:00'):
            continue
        repeated = row['quality'] == 'repeat'
        if run and (not repeated or minute != run[-1] + timedelta(minutes=1)):
            if len(run) > 10:
                holes.append(dict(start=run[0].isoformat(), end=run[-1].isoformat(), minutes=len(run)))
            run = []
        if repeated:
            run.append(minute)
        batch = row.get('batch_id')
        public = row['quality'] == 'backfill' and batch in BACKFILL_SOURCES
        label = source if public else minute
        points.append(dict(minute=label.isoformat(), source_at=source.isoformat(), quality=row['quality'],
                           repeat_lag_seconds=float(row['repeat_lag_seconds']),
                           public_fill=public, fill_source=BACKFILL_SOURCES.get(batch) if public else None,
                           price=float(row['price']) if row['price'] is not None else None,
                           bucket=(label+timedelta(minutes=5-label.minute%5)).strftime('%Y-%m-%d %H:%M:%S'),
                           # 分时(trend)轴是1分钟收盘标签；5分钟轴仍用 bucket。
                           trend_key=label.strftime('%Y-%m-%d %H:%M:00')))
    if len(run)>10:
        holes.append(dict(start=run[0].isoformat(), end=run[-1].isoformat(), minutes=len(run)))
    return dict(status='ready',points=points,holes=holes)


def published_fills(evidence, bars):
    """Keep the raw outage trail but label the actual displayed fill."""
    if not bars:
        return evidence
    winners = {b['ts']: b for b in bars}
    points = []
    for point in evidence['points']:
        winner = winners.get(point['trend_key']) if point['public_fill'] else None
        if winner:
            if winner['quality']=='ok':
                continue
            point = dict(point, fill_source=winner['source'], price=winner['close'],
                         src=winner['src'], fetched_at=winner['fetched_at'])
        points.append(point)
    return {**evidence, 'points':points}


async def chart_provenance(code,day,as_of):
    async with engine.connect() as db:
        rows=(await db.execute(QUERY,dict(code=code,day=day,as_of=as_of))).mappings().all()
    if not rows:
        from app.datahub.parquet_query import minute_range
        from app.services.market_minute_archive import archive_path
        if archive_path(day).is_file():
            archived = await asyncio.to_thread(minute_range,code,day.isoformat(),day.isoformat(),
                                               layout='sample',asof=as_of)
            rows = [r for r in archived if r['quality'] in ('backfill','repeat') and r['minute']<=as_of]
    evidence=describe(rows)
    if any(p['public_fill'] for p in evidence['points']):
        try:
            bars=await asyncio.to_thread(read_bars,day,code,as_of=as_of)
            return published_fills(evidence,bars)
        except (sqlite3.Error,OSError,ValueError) as exc:
            logging.getLogger(__name__).warning('无法核对分时补位来源 %s',type(exc).__name__)
    return evidence
