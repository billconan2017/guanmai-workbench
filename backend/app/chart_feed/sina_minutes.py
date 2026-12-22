"""Sina public 1m candles: fill vendor minute holes, never replace vendor data.

Measured 2026-12-15 (see memory/2026-12-15.md): quotes.sina.cn getKLineData
scale=1 tolerates bursts; the sampled feed carried LEFT labels (the 09:51 bar was still
growing at wall 09:51:36, finalized by 09:52). Volume is shares, amount yuan;
verified against vendor cumulative counters (600519 09:51 bar volume 72290
shares = 722.9 lots between vendor 0.33万手@09:50 and 0.40万手@09:51).

The adapter also recognizes the 12/18 right-labelled opening sequence.

Design invariants (public-quote-fallback-leg):
- Only completed minutes are accepted: label + 1 minute <= wall clock.
- Stored as quality='backfill' in wb_market_minute. v_minute_ok filters
  quality='ok', so vendor sampling always wins on every existing read path;
  this leg is read ONLY through the explicit gap-fill readers below.
- No vendor receipt, feed receipt or observation is ever manufactured.
- Per-code rate limit; one sweep per minute for the sim candidate pool,
  on-demand (rate-limited) for a chart the user actually opens.
"""
import asyncio
import json
import logging
import re
from datetime import date, datetime

import httpx
from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH

from app.adapters.sina import BATCH_ID, SOURCE_API, fetch_minutes, parse_bars, DATALEN, HEADERS, KLINE_URL
from app.services.merge_sources import publish_public

MIN_INTERVAL = 60          # per-code public fetch floor
CONCURRENCY = 8
MAX_CODES_PER_FILL = 64    # bounded transport per call (sim pool + open charts)
_last_fetch = {}           # (day, code) -> datetime of last transport
_lock = asyncio.Lock()
log = logging.getLogger(__name__)


async def fill_codes(codes, day, now):
    """Fetch public 1m bars for codes and store them as quality='backfill'.

    Only holes are filled: a minute that already has any row (ok/repeat/
    backfill) is left untouched. Returns the number of newly stored minutes.
    """
    codes = [c for c in dict.fromkeys(codes) if re.fullmatch(r'\d{6}', c)]
    if not codes:
        return 0
    async with _lock:
        due = [c for c in codes
               if (last := _last_fetch.get((day, c))) is None or (now - last).total_seconds() >= MIN_INTERVAL]
        due = due[:MAX_CODES_PER_FILL]
        if not due:
            return 0
        for c in due:
            _last_fetch[(day, c)] = now
        rows_by_code = {}
        semaphore = asyncio.Semaphore(CONCURRENCY)

        async def one(client, code):
            async with semaphore:
                rows_by_code[code] = await fetch_minutes(client, code, day, now)

        async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
            await asyncio.gather(*(one(client, c) for c in due))
    # Independent display projection. The legacy PG capture below is
    # still insert-only and retains its original first-writer contract.
    from app.services.market_minute_archive import archive_path
    if await asyncio.to_thread(archive_path(date.fromisoformat(day)).exists):
        return 0
    await publish_public('sina', SOURCE_API, rows_by_code, day, now)
    added = 0
    async with engine.begin() as conn:
        await conn.execute(text('SELECT pg_advisory_xact_lock(1296911957, CAST(:d AS int))'),
                           dict(d=int(day.replace('-', ''))))
        if await asyncio.to_thread(archive_path(date.fromisoformat(day)).exists):
            return 0
        for code, rows in rows_by_code.items():
            if not rows:
                continue
            packed = json.dumps(rows, separators=(',', ':'), allow_nan=False)
            result = await conn.execute(text("""
                INSERT INTO wb_market_minute
                (trade_date,minute,code,open,high,low,price,prev_close,pct,volume,amount,source_at,
                 batch_id,quality,first_source_at,first_seen_at,observed_at)
                SELECT CAST(:day AS text)::date,r.minute - interval '1 minute',:code,r.open,r.high,r.low,r.price,NULL,NULL,
                       r.volume,r.amount,r.source_at,:batch,'backfill',r.source_at,:observed,:observed
                FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(
                    minute timestamptz,open numeric,high numeric,low numeric,price numeric,
                    volume numeric,amount numeric,source_at timestamptz)
                ON CONFLICT (trade_date,minute,code) DO NOTHING"""),
                dict(day=day, code=code, rows=packed, batch=BATCH_ID,
                     observed=datetime.fromisoformat(rows[0]['fetched_at']) if rows[0].get('fetched_at') else now))
            added += result.rowcount
    return added


async def read_backfill(codes, day, now):
    """Gap-fill minute rows shaped like v_minute_ok rows, for explicit callers."""
    codes = list(dict.fromkeys(codes))
    if not codes:
        return {}
    async with engine.connect() as conn:
        result = await conn.execute(text("""
            SELECT code,trade_date,minute,open,high,low,price,volume,amount,source_at,observed_at,quality
            FROM wb_market_minute
            WHERE trade_date=CAST(:day AS text)::date AND code=ANY(CAST(:codes AS varchar[]))
              AND quality='backfill' AND minute<=:at AND source_at<=:at AND observed_at<=:at
            ORDER BY code,minute"""), dict(day=day, codes=codes, at=now))
        grouped = {}
        for row in result.mappings():
            grouped.setdefault(row['code'], []).append(dict(row))
    return grouped


async def pool_codes(day, now):
    """Shared candidate universe for every public-minute fill leg: today's sim
    signals + open simulated positions + currently leased charts. Each leg
    applies its own per-code rate limit on top of this list."""
    codes = []
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT DISTINCT code FROM wb_paper_signals WHERE trade_date=:day"), dict(day=day))).scalars().all()
        codes.extend(rows)
        held = (await conn.execute(text(
            "SELECT state->'positions' FROM wb_sim_account WHERE id=1"))).scalar()
        codes.extend(p['code'] for p in (held or []) if not p.get('closed_at'))
    from app.chart_feed import collector as collector_module
    try:
        control = collector_module.instance().control
        from contextlib import closing
        def leased_codes():
            with closing(control.connect()) as db:
                return [r[0] for r in db.execute(
                    'SELECT code FROM watches WHERE day=? AND expires>? ORDER BY expires DESC',
                    (day, now.timestamp()))]
        codes.extend(await asyncio.to_thread(leased_codes))
    except Exception:
        log.debug('minute fill: watch list unavailable', exc_info=True)
    return codes


async def fill_pool(now=None):
    """Collector cron leg: sim/shadow candidate pool + currently leased charts.

    Bounded by MAX_CODES_PER_FILL and the per-code MIN_INTERVAL; only runs in
    session on a trade day. Vendor sampling keeps arriving independently and
    always wins on read; this only adds minutes the vendor never delivered.
    """
    now = now or datetime.now(SH)
    day = now.date().isoformat()
    from app.chart_feed.collector import trading_phase
    from app.services.market_session import session_state, stored_calendar
    if not trading_phase(now) or now.weekday() >= 5:
        return 0
    if session_state(day, await stored_calendar())['state'] != 'open':
        return 0
    return await fill_codes(await pool_codes(day, now), day, now)


def reset():
    _last_fetch.clear()
