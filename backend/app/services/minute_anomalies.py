"""Read the classified invalid samples for one Shanghai session, in SQL or its archive."""
import asyncio
from datetime import date, datetime, time, timedelta
import logging

import duckdb
import pyarrow.parquet as pq
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.services.data_evidence import SH
from app.services.market_minute_archive import archive_path, archive_schema

log = logging.getLogger(__name__)

# The invalid warehouse label stays intact. Both storage backends classify the
# same local minute using bound instants, independent of database session timezone.
_GROUPS = """
WITH samples AS NOT MATERIALIZED (
    SELECT code, minute, quality, open, high, low, price FROM {warehouse}
    WHERE trade_date=:day
), classified AS (
    SELECT CASE WHEN left(code,2) IN ('00','60','30','68','92') THEN left(code,2)
                ELSE '其他' END AS board,
           minute>=:auction_start AND minute<:auction_end AS auction,
           open IS NULL AND high IS NULL AND low IS NULL AND price IS NULL AS no_prices,
           code, minute
    FROM samples WHERE quality='invalid'
), grouped AS (
    SELECT board, auction, count(*) AS n, count(DISTINCT code) AS symbols,
           count(*) FILTER (WHERE no_prices) AS all_null_ohlc,
           min(minute) AS first_at, max(minute) AS last_at
    FROM classified GROUP BY board, auction
)
SELECT g.* FROM (SELECT 1 FROM samples LIMIT 1) AS present LEFT JOIN grouped g ON true
ORDER BY board, auction
"""


def _archived(path, params):
    if not pq.read_schema(path).equals(archive_schema(), check_metadata=True):
        raise ValueError('分钟归档结构不匹配')
    sql = _GROUPS.format(warehouse='read_parquet($path)').replace(':', '$')
    with duckdb.connect(config={'threads': 1, 'async_threads': '1', 'autoload_known_extensions': False,
                                'autoinstall_known_extensions': False}) as db:
        result = db.execute(sql, {**params, 'path': str(path)})
        fields = [col[0] for col in result.description]
        return [dict(zip(fields, row)) for row in result.fetchall()]


def _summary(day, source, groups):
    items = []
    total = excluded = all_null = 0
    for row in groups:
        if row['board'] is None:  # The session exists, with no invalid samples.
            continue
        total += row['n']
        all_null += row['all_null_ohlc']
        if row['auction']:
            excluded += row['n']
            continue
        items.append(dict(board=row['board'], kind='invalid_no_ohlc', rows=row['n'],
                          symbols=row['symbols'], all_null_ohlc=row['all_null_ohlc'],
                          first_minute=row['first_at'].astimezone(SH).strftime('%H:%M'),
                          last_minute=row['last_at'].astimezone(SH).strftime('%H:%M')))
    return dict(day=day.isoformat(), status='ready', source=source, invalid_total=total,
                auction_excluded=excluded, all_null_ohlc=all_null,
                by_kind={'invalid_auction': excluded, 'invalid_no_ohlc': total-excluded}, items=items)


async def report(day: date):
    auction = datetime.combine(day, time(9, 30), SH)
    params = dict(day=day, auction_start=auction, auction_end=auction+timedelta(minutes=1))
    error = None
    try:
        async with engine.connect() as db:
            groups = (await db.execute(text(_GROUPS.format(warehouse='wb_market_minute')), params)).mappings().all()
        if groups:
            return _summary(day, 'wb_market_minute', groups)
    except (SQLAlchemyError, OSError):
        log.warning('分钟异常统计数据库暂不可读 %s', day, exc_info=True)
        error = '分钟数据库暂不可读'
    try:
        path = archive_path(day)
        if path.is_file():
            groups = await asyncio.to_thread(_archived, path, params)
            if groups:
                return _summary(day, 'minutes_market', groups)
    except (OSError, ValueError, duckdb.Error):
        log.warning('分钟异常统计归档不可读 %s', day, exc_info=True)
        error = '分钟归档无法核验'
    return dict(day=day.isoformat(), status='unavailable' if error else 'missing', source=None,
                reason=error or '当日无分钟采样', invalid_total=None,
                auction_excluded=None, all_null_ohlc=None, by_kind=None, items=[])
