"""柚子 XMIN 1m candles as a second local fill leg (same store, same convention).

Measured 2026-12-18 against live vendor rows (000586/600519), settled at lunch:
- bars carry RIGHT (close) labels: bar T covers [T-1min, T). Proof: the static
  lunch series has 121 bars 09:30..11:30 and the 11:30 bar holds real volume
  (a left label would put it in the lunch break); vendor cumulative-amount
  residuals falsify the left-label reading (partial-minute turnover would
  exceed a whole bar). Probe at wall 11:24:44: the 11:24 bar was frozen and
  the 11:25 bar still growing — right-label behaviour.
- the 09:30 bar is the call auction (000586: 62288 手 / 77,112,544 元). It is
  merged into the first continuous minute (published 09:31), exactly like the
  sina leg whose first bar also carries the auction. Cross-check:
  youzi 09:30+09:31 = 107501 手 ≈ sina first bar 107554 手.
- volume is already 手 (lots), amount is 元: 600519 09:30 volume 358 手 x 100
  shares x 1490.0 = 53,342,000 = amount. No unit conversion on this leg.
- avg_price is the day-to-date VWAP, not a per-minute field; it is never stored.

Design invariants (identical to sina_minutes, the sibling public leg):
- Only completed minutes are accepted: close label + 5s settle guard <= now.
- Stored as quality='backfill', batch_id='youzi1m' in wb_market_minute with
  minute = close label - 1min (left) and source_at = close label, the exact
  table convention _backfill_row validates (identical to the sina leg).
- v_minute_ok filters quality='ok', so vendor sampling always wins on every
  existing read path; this leg only fills labels nobody delivered.
- No vendor receipt, feed receipt or observation is ever manufactured.
- Bounded transport: <=20 codes per upstream call (XMIN limit), one batch per
  minute for the shared candidate pool, per-code 60s floor.
"""
import asyncio
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH

from app.adapters.youzi import BATCH_ID, SOURCE_API, fetch_minutes, parse_bars, SETTLE_GUARD
from app.services.merge_sources import publish_public

MIN_INTERVAL = 60          # per-code fetch floor (pool sweep + on-demand chart)
MAX_CODES_PER_FILL = 60    # 3 upstream calls of <=20 codes per sweep
UPSTREAM_BATCH = 20        # XMIN codes-per-request limit
_last_fetch = {}           # (day, code) -> datetime of last transport
_lock = asyncio.Lock()
log = logging.getLogger(__name__)


def _lunch_rechecks(day, now, codes, due, folder=None):
    """Retry BJ no-trade tails only in spare places of an existing XMIN call."""
    spare=(-len(due)) % UPSTREAM_BATCH
    if not spare or not '13:02'<=now.strftime('%H:%M')<'14:00':
        return []
    folder=folder or Path.home()/'.local/share/guanmai/health'
    for name in ('chart-tails','chart-fill'):
        try:
            job=json.loads((folder/f'{name}-{day}-1130.json').read_bytes())
        except (OSError,ValueError):
            continue
        if (not isinstance(job,dict) or job.get('day')!=day or job.get('through')!='11:30'
                or job.get('status')!='partial' or not isinstance(job.get('missing_codes'),list)):
            continue
        return list(dict.fromkeys(c for c in job['missing_codes'] if isinstance(c,str)
                     and re.fullmatch('92[0-9]{4}',c) and c not in codes
                     and (day,c) not in _last_fetch))[:spare]
    return []


async def fill_codes(codes, day, now, *, display_only=()):
    """Fetch 柚子 1m bars for codes and store them as quality='backfill'.

    Only holes are filled: a minute that already has any row (ok/repeat/
    backfill from any leg) is left untouched. Returns newly stored minutes.
    """
    codes = [c for c in dict.fromkeys(codes) if re.fullmatch(r'\d{6}', c)]
    if not codes:
        return 0
    # 跨腿去重：sina 腿已覆盖的分钟不再发布柚子行。两腿首根都含竞价
    # （sina 左标签 09:30→发布 09:31；柚子右标签 09:31 并入竞价→发布 09:31），
    # 若各落一个标签会在相邻两分钟双计竞价量。sina 是主补洞腿，柚子只补
    # sina 没有的分钟；读取侧 _backfill_row 仍按 source_at 发布，标签不漂移。
    async with engine.connect() as conn:
        owned = (await conn.execute(text("""
            SELECT code, to_char((minute + interval '1 minute') AT TIME ZONE 'Asia/Shanghai','HH24:MI') AS hm
            FROM wb_market_minute
            WHERE trade_date=CAST(:day AS text)::date AND code=ANY(CAST(:codes AS varchar[]))
              AND batch_id='sina1m' AND quality='backfill'
        """), dict(day=day, codes=codes))).all()
    sina_hm = {}
    for code, hm in owned:
        sina_hm.setdefault(code, set()).add(hm)
    async with _lock:
        due = [c for c in codes
               if (last := _last_fetch.get((day, c))) is None or (now - last).total_seconds() >= MIN_INTERVAL]
        # Sweep the least recently requested names first; ties favour the core pool.
        due.sort(key=lambda c: _last_fetch.get((day,c), datetime.min.replace(tzinfo=SH)))
        due = due[:MAX_CODES_PER_FILL]
        if not due:
            return 0
        extra=_lunch_rechecks(day,now,codes,due)
        if extra:
            due.extend(extra)
            display_only=set(display_only).union(extra)
        for c in due:
            _last_fetch[(day, c)] = now
        rows_by_code = {}
        for start in range(0, len(due), UPSTREAM_BATCH):
            chunk = due[start:start + UPSTREAM_BATCH]
            try:
                # One slow 20-stock response must not consume the entire cron slot.
                async with asyncio.timeout(15):
                    batch = await fetch_minutes(chunk, day, now)
                rows_by_code.update({c: rows for c, rows in batch.items() if c in chunk})
            except Exception as exc:  # noqa: BLE001 — 一条腿失败不影响另一条
                log.warning('柚子分钟补洞异常 %s (%s)', day, type(exc).__name__)
    # Independent display projection. The legacy PG capture below is
    # still insert-only and retains its original first-writer contract.
    from app.services.market_minute_archive import archive_path
    if await asyncio.to_thread(archive_path(date.fromisoformat(day)).exists):
        return 0
    await publish_public('youzi', SOURCE_API, rows_by_code, day, now)
    added = 0
    async with engine.begin() as conn:
        await conn.execute(text('SELECT pg_advisory_xact_lock(1296911957, CAST(:d AS int))'),
                           dict(d=int(day.replace('-', ''))))
        if await asyncio.to_thread(archive_path(date.fromisoformat(day)).exists):
            return 0
        for code, rows in rows_by_code.items():
            if not rows or code in display_only:
                continue
            rows = [r for r in rows if r['volume'] is not None and r['amount'] is not None]
            skip = sina_hm.get(code)
            if skip:
                # 发布标签 = source_at（区间结束）。sina 已拥有的发布分钟直接丢弃，
                # 避免竞价量在 09:30/09:31 相邻两分钟各记一次。
                rows = [r for r in rows if r['source_at'][11:16] not in skip]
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


async def observation_extras(day, core):
    """The frozen auction basket is wider than the account's signal pool."""
    async with engine.connect() as conn:
        frozen = (await conn.execute(text(
            'SELECT codes FROM wb_auction_poll_days WHERE trade_date=:day'), {'day':day})).scalar()
    return [code for code in dict.fromkeys(frozen or [])
            if isinstance(code,str) and re.fullmatch('[0-9]{6}',code) and code not in core][:50]


async def fill_pool(now=None):
    """Shared candidate names plus the chart-only frozen auction observations.

    Runs only in session on a trade day. Vendor sampling and the sina leg keep
    arriving independently; ON CONFLICT DO NOTHING means whichever leg lands a
    label first owns it, and vendor rows always win on read.
    """
    now = now or datetime.now(SH)
    day = now.date().isoformat()
    from app.chart_feed.collector import trading_phase
    from app.chart_feed.sina_minutes import pool_codes
    from app.services.market_session import session_state, stored_calendar
    if not trading_phase(now) or now.weekday() >= 5:
        return 0
    if session_state(day, await stored_calendar())['state'] != 'open':
        return 0
    core = await pool_codes(day, now)
    try:
        extra = await observation_extras(day, core)
    except Exception as exc:
        log.warning('竞价池分时补充暂不可读 %s (%s)',day,type(exc).__name__)
        extra = []
    # Subsecond cron jitter must not skip an entire sweep. Never shorten
    # a 60-second per-symbol cooldown or make a second call in the same slot.
    delays = [MIN_INTERVAL-(now-last).total_seconds() for code in core+extra
              if (last:=_last_fetch.get((day,code))) is not None]
    delay = max((d for d in delays if 0<d<=1),default=0)
    if delay:
        await asyncio.sleep(delay)
        now = datetime.now(SH)
        if now.date().isoformat()!=day or not trading_phase(now):
            return 0
    if extra:
        return await fill_codes(core+extra, day, now, display_only=set(extra))
    return await fill_codes(core, day, now)


def reset():
    _last_fetch.clear()
