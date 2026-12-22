"""Read-only display coverage of the latest *source minute*, independent of account gates."""
from datetime import date, datetime, timedelta

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import records, source_date
from app.services.data_evidence import SH

MAX_AGE_SECONDS = 120


def coverage_state(fresh_n):
    if fresh_n >= 4000:
        return 'live'
    return 'partial' if fresh_n >= 1000 else 'stale'


async def latest_coverage(day, *, universe=None, is_trade_day=None, now=None):
    """The denominator is the dated security master, not candidates or raw quote packets."""
    from app.services.workbench import code_of

    now = (now or datetime.now(SH)).astimezone(SH)
    day_date = date.fromisoformat(day)
    async with engine.connect() as conn:
        if universe is None or is_trade_day is None:
            facts = (await conn.execute(text("""
                SELECT api, payload FROM wb_evidence
                WHERE trade_date=:day AND api IN ('basic_stock_list','basic_trade_calendar')
                  AND status IN ('ready','local')
            """), {'day': day})).all()
            facts = dict(facts)
            if universe is None:
                universe = {code_of(r) for r in records(facts.get('basic_stock_list'))}
            if is_trade_day is None and isinstance(facts.get('basic_trade_calendar'), list):
                is_trade_day = any(source_date(d) == day for d in facts['basic_trade_calendar'])
        codes = sorted({code for code in universe if code})
        # The PK guarantees a unique code in each minute. Intersect with the local
        # A-share master: the vendor response can also include non-universe instruments.
        # Read all qualities only for the explicitly labelled same-minute diagnostics.
        row = (await conn.execute(text("""
            WITH latest AS (
                SELECT max(minute) AS stamp FROM v_minute_ok
                WHERE trade_date=:day AND minute<=:now AND observed_at<=:now
                  AND (:missing_universe OR code=ANY(CAST(:codes AS varchar[])))
            )
            SELECT l.stamp AS minute, count(m.code) AS raw_n,
                   count(names.code) AS recorded_n,
                   count(names.code) FILTER (WHERE m.quality='ok') AS valid_n,
                   count(names.code) FILTER (WHERE m.quality='ok'
                        AND m.source_at BETWEEN :cutoff AND :now) AS fresh_n,
                   max(m.source_at) FILTER (WHERE names.code IS NOT NULL AND m.quality='ok'
                        AND m.source_at<=:now) AS source_at
            FROM latest l LEFT JOIN wb_market_minute m
                ON m.trade_date=:day AND m.minute=l.stamp AND m.observed_at<=:now
            LEFT JOIN unnest(CAST(:codes AS varchar[])) AS names(code) ON names.code=m.code
            GROUP BY l.stamp
        """), {'day': day_date, 'now': now, 'cutoff': now - timedelta(seconds=MAX_AGE_SECONDS),
               'codes': codes, 'missing_universe': not codes})).mappings().one()
        # Compare one identical as-of minute across tiers; an invalid quote never
        # counts. A carry belongs only in the labelled fill-inclusive numerator.
        tiers = (await conn.execute(text("""
            WITH latest AS (
                SELECT max(minute) AS stamp FROM wb_market_minute
                WHERE trade_date=:day AND minute<=:now AND observed_at<=:now
                  AND quality IN ('ok','backfill','repeat') AND code=ANY(CAST(:codes AS varchar[]))
            )
            SELECT l.stamp, count(m.code) FILTER (WHERE m.quality='ok') AS ok,
                   count(m.code) FILTER (WHERE m.quality IN ('ok','backfill')) AS with_backfill,
                   count(m.code) AS with_repeat
            FROM latest l LEFT JOIN wb_market_minute m ON m.trade_date=:day AND m.minute=l.stamp
                AND m.observed_at<=:now AND m.quality IN ('ok','backfill','repeat')
                AND m.code=ANY(CAST(:codes AS varchar[]))
            GROUP BY l.stamp
        """),dict(day=day_date, now=now, codes=codes))).mappings().one()
    result = describe_coverage(day, now, row, len(codes), is_trade_day)
    result['tiers'] = {k:tiers[k] if tiers['stamp'] else None for k in ('ok','with_backfill','with_repeat')}
    result['tiers']['minute'] = tiers['stamp'].astimezone(SH).isoformat() if tiers['stamp'] else None
    return result


def describe_coverage(day, now, row, total, is_trade_day):
    # Without a daily stock master the source-minute and size still describe the raw
    # batch, but cannot establish the latest *A-share* minute or its fresh numerator.
    raw_minute = row['minute'].astimezone(SH).isoformat() if row['minute'] else None
    minute = raw_minute if total else None
    stamp = row['source_at'] if total else None
    clock = now.strftime('%H:%M')
    continuous = '09:30' <= clock < '11:30' or '13:00' <= clock < '15:00'
    fresh_n = None
    if not total:
        status = 'missing'
    elif day < now.date().isoformat():
        status = 'archive' if minute else 'missing'
    elif day != now.date().isoformat() or is_trade_day is None:
        status = 'missing'
    elif not is_trade_day or not continuous:
        status = 'closed'
    else:
        fresh_n = int(row['fresh_n'])
        status = coverage_state(fresh_n)
    return {
        'day': day, 'status': status, 'minute': minute, 'raw_minute': raw_minute,
        'source_at': stamp.astimezone(SH).isoformat() if stamp else None,
        'as_of': now.isoformat(), 'fresh_n': fresh_n, 'universe_n': total or None,
        'recorded_n': row['recorded_n'] if total else None, 'valid_n': row['valid_n'] if total else None,
        'raw_n': row['raw_n'], 'max_age_seconds': MAX_AGE_SECONDS,
        'source': 'wb_market_minute', 'universe_source': 'basic_stock_list',
    }
