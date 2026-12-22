"""Fixed 50-code opening-auction poller (09:15–09:25, 15s rounds).

Composition 20+20+10, frozen once per day from the previous session's REAL
frozen review batch (never reconstructed from today's data):
  hot  20 — previous-day hot_codes, in the frozen preparation order
           (overlap / industry_count / amount desc);
  obs  20 — previous-day observation pool (payload.observation.rows, the real
           close-auction funnel output) not already in hot, then the remaining
           frozen preparation ranking in the same frozen order;
  pick 10 — previous-day paper signals (frozen strategies), signal order.
Short groups are reported honestly; the list is never padded with new names.

Each round uses the same 20+20+10 market_quote_multi transports as before,
but retains their separate receive clocks. Ordinary rounds stop at 09:25:
no new request is issued at or after 09:25:00. The final matching cross-check
is a separate read-only verification against the stored 09:26 four-ranking
auction evidence (auction_evidence.collect / wb_evidence), never a new poll.

Rate limiting and the trading-day gate stay in force: every call goes through
the shared liangmai client (wire slots, attempt budget, cooldown). Three
consecutive rounds with 429/timeout switch the cadence to 30s and count the
backoff; one clean round restores 15s.
"""
import asyncio
import json
import logging
from datetime import date, datetime, timedelta

from sqlalchemy import text

from app.services import disclosure_guard
from app.database import engine
from app.liangmai.client import liangmai
from app.liangmai.parsing import number, snapshot_records
from app.services.data_evidence import SH, quote_time
from app.services.market_session import session_state, stored_calendar

VERSION = 'auction-poll-v1'
WINDOW_START = '09:15:00'
WINDOW_STOP = '09:25:00'          # ordinary rounds never start at/after this
CADENCE = 15
BACKOFF_CADENCE = 30
BACKOFF_STREAK = 3                # consecutive 429/timeout rounds
SOURCE_AGE_LIMIT = 30             # seconds, quote source age at receipt
GROUP_SIZES = (('hot', 20), ('obs', 20), ('pick', 10))
# Auction match-price columns, in priority order, exactly as the stored 09:26
# four-ranking payload spells them. Never fall back across types: an unparsable
# column is a missing price, not a zero.
PRICE_KEYS = ('当前价', '最新价', '现价', 'p')
QUOTE_FIELDS = ('p', 'yc', 'o', 'h', 'l', 'v')
BATCH_SIZE = 20  # same limit as LiangmaiClient._batches
LOGGER = logging.getLogger(__name__)


async def _sleep(seconds):
    await asyncio.sleep(seconds)

_task = None
_day_state = {}
_review_task = None
_review_slot = None
_verified_day = None


def _hm(now):
    return now.strftime('%H:%M:%S')


def in_window(now):
    return now.weekday() < 5 and WINDOW_START <= _hm(now) < WINDOW_STOP


def round_due(now, last_round_at, cadence):
    """True when an ordinary round may START now (never at/after 09:25)."""
    if not in_window(now):
        return False
    if last_round_at is None:
        return True
    return (now - last_round_at).total_seconds() >= cadence - 0.05


def is_rate_error(response):
    code = str(response.get('code'))
    if code in ('429', '60036', 'deadline_exceeded', 'transport_error', 'not_connected'):
        return True
    meta = response.get('_meta') or {}
    # A partial round whose batches hit rate limits/timeouts is not healthy:
    # batchErrors carry per-batch codes the round-level 'partial_data' hides.
    return any(str(c) in ('429', '60036', 'deadline_exceeded', 'transport_error', 'not_connected')
               for c in (meta.get('batchErrors') or []))


def is_timeout(response):
    if str(response.get('code')) in ('deadline_exceeded', 'transport_error'):
        return True
    meta = response.get('_meta') or {}
    return any(str(c) in ('deadline_exceeded', 'transport_error')
               for c in (meta.get('batchErrors') or []))


def next_cadence(cadence, streak, response_ok):
    """3 consecutive 429/timeout rounds -> 30s; a clean round restores 15s."""
    if response_ok:
        return CADENCE, 0, False
    streak += 1
    if streak >= BACKOFF_STREAK and cadence != BACKOFF_CADENCE:
        return BACKOFF_CADENCE, streak, True
    return cadence, streak, False


def _dedupe(values):
    """Keep the first occurrence: source order is the reproducible presentation
    order, duplicates never widen a group."""
    seen, out = set(), []
    for v in values:
        if v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def _halted(row):
    # A zero price, unchanged tick or zero volume does not prove suspension.
    for key in ('is_suspended', 'halted', 'trade_status', '交易状态'):
        value = row.get(key)
        if isinstance(value, bool) and key in ('is_suspended', 'halted'):
            return value
        if value in ('停牌', '临时停牌', '全天停牌', 'suspended', 'halted'):
            return True
        if value in ('正常', '交易', '复牌', 'trading'):
            return False
    return None


def _disclosed_halts(day, received):
    # Only a known, explicitly dated stop is a halt. A risk tag alone is not.
    snapshot = disclosure_guard.screening(day, received)
    asof = quote_time(snapshot.get('asof'))
    if (snapshot.get('status') not in ('ready', 'partial') or not asof
            or asof.date().isoformat() != day or asof > received):
        return {}
    return {hit['code']: asof.isoformat() for hit in snapshot['items']
            if hit.get('halt_day') == day and hit.get('code')
            and (available := quote_time(hit.get('available_at'))) and available <= asof}


def quote_metrics(row, received, *, batch_received=None, previous=None, halt_asof=None):
    """Per-code receipt quality for one round. Source age uses the provider
    timestamp only; collection time is never substituted for it."""
    stamp = quote_time(row.get('t'))
    price, base = number(row.get('p')), number(row.get('yc'))
    valid_price = price is not None and price > 0 and base is not None and base > 0
    age = (received - stamp).total_seconds() if stamp else None
    fresh = stamp is not None and 0 <= age <= SOURCE_AGE_LIMIT
    # Keep existing counts measured at round close. A later batch cannot
    # turn a future-dated first batch into a valid observation.
    batch_received = batch_received or received
    fields = {k: number(row.get(k)) is not None for k in QUOTE_FIELDS}
    volume = number(row.get('v'))
    halted = True if halt_asof else _halted(row)
    quote_at = stamp.isoformat() if stamp else None
    last = quote_time(previous)
    repeated = bool(stamp and stamp == last)
    regressed = bool(stamp and last and stamp < last)
    advanced = bool(stamp and stamp <= batch_received <= received
                    and stamp.date() == received.date() and in_window(stamp)
                    and in_window(received) and (not last or stamp > last))
    fresh_priced = bool(fresh and valid_price)
    usable = fresh_priced and advanced and halted is not True
    return dict(quote_at=quote_at, batch_received_at=batch_received.isoformat(),
                fresh_priced=fresh_priced, usable=usable, halted=halted, halt_asof=halt_asof,
                repeated=repeated, regressed=regressed, source_advanced=advanced,
                zero_volume=volume == 0 if volume is not None else None,
                values={key: number(row.get(key)) for key in QUOTE_FIELDS},
                source_age_seconds=round(age, 3) if age is not None else None,
                source_fresh=fresh, price_valid=valid_price,
                pct=round((price / base - 1) * 100, 4) if valid_price else None,
                fields_valid=fields,
                fields_valid_count=sum(fields.values()))


async def frozen_universe(day):
    """Freeze the 50-code list from the previous trading day's real records.
    Returns (codes, groups, provenance). Never pads, never invents names."""
    async with engine.connect() as c:
        previous = (await c.execute(text(
            "SELECT max(trade_date) FROM wb_paper_batches WHERE phase='review' AND trade_date<:day"),
            {'day': day})).scalar()
        if not previous:
            return [], {}, {'state': 'no_previous_review', 'previous_date': None}
        payload = (await c.execute(text(
            "SELECT payload FROM wb_paper_batches WHERE phase='review' AND trade_date=:d"),
            {'d': previous})).scalar() or {}
        signals = (await c.execute(text(
            "SELECT code FROM wb_paper_signals WHERE trade_date=:d ORDER BY id"),
            {'d': previous})).scalars().all()
    hot_all = _dedupe(str(x) for x in (payload.get('hot_codes') or []))
    obs_pool = _dedupe(str(r.get('code')) for r in ((payload.get('observation') or {}).get('rows') or [])
                       if r.get('code'))
    prep_rows = _dedupe(str(r.get('code')) for r in (payload.get('rows') or []) if r.get('code'))
    # Every source is a previous-day frozen record (never today's) and is used
    # in its recorded order, so the rendered presentation order is reproducible:
    # hot = ranking order, obs = funnel order, pick = preparation ranking order
    # with the day's signals (by id) appended as the remaining frozen records.
    obs_all = obs_pool + [c for c in hot_all if c not in set(obs_pool)]
    pick_all = prep_rows + [c for c in signals if c not in set(prep_rows)]
    # A share group can be intrinsically short (a previous day may record fewer
    # observation/selection codes than the quota). Allocation order keeps scarce
    # groups first: obs reserves its quota from the observation funnel before hot
    # takes anything, and pick reserves from the frozen preparation ranking before
    # the two larger groups are topped up. Reserve-then-backfill never lets a
    # larger group starve a scarce one, and the single 'taken' set guarantees 50
    # distinct real codes with no invented or padded entries.
    ORDER = ('obs', 'pick', 'hot')
    sources = {'hot': hot_all, 'obs': obs_all, 'pick': pick_all}
    # Never reinterpret a prior session using today's disclosure list.
    checked = datetime.now(SH)
    disclosure = None
    veto = set()
    if checked.date().isoformat() == day and checked.strftime("%H:%M") < "09:30":
        snapshot = await asyncio.to_thread(disclosure_guard.screening, day, checked)
        names = {r.get("code"): r.get("name") for r in payload.get("rows") or []}
        disclosure = disclosure_guard.exclusions(snapshot, (
            {"code": code, "name": names.get(code)}
            for code in dict.fromkeys(hot_all + obs_all + pick_all)
        ))
        veto = {item["code"] for item in disclosure["blocked"]}
    quota = dict(GROUP_SIZES)
    groups = {name: [] for name in ORDER}
    taken = set()
    def _take(name, pool):
        room = quota[name] - len(groups[name])
        for code in pool:
            if room <= 0:
                return
            if code in taken or code in veto:
                continue
            groups[name].append(code)
            taken.add(code)
            room -= 1
    for name in ORDER:                      # pass 1: reserve each group's own pool
        _take(name, sources[name])
    for name in ORDER:                      # pass 2: backfill from the same pools
        _take(name, sources[name])
    codes = [c for name, _ in GROUP_SIZES for c in groups[name]]
    pools = {'hot': hot_all, 'obs': obs_pool, 'pick': prep_rows}
    provenance = dict(state='frozen', previous_date=previous,
                      source='wb_paper_batches.review(hot_codes/observation.rows) + wb_paper_signals',
                      requested={name: size for name, size in GROUP_SIZES},
                      actual={name: len(groups[name]) for name in ORDER},
                      pool_sizes={name: len(v) for name, v in pools.items()},
                      filled_from={name: 'own' if len(groups[name]) <= len(pools[name]) else 'own+backfill'
                                   for name in ORDER},
                      allocation_order=list(ORDER),
                      order=[dict(code=c, group=name, index=i + 1)
                             for name, _ in GROUP_SIZES for i, c in enumerate(groups[name])],
                      short={name: size - len(groups[name]) for name, size in GROUP_SIZES
                             if len(groups[name]) < size},
                      note='名单来自前一交易日真实冻结记录（观察池漏斗/预备排序/热点排序/信号）；'
                           '稀缺组先留名额再从同一冻结池补满，顺序可复原；不足如实标注，不以当日数据补造。')
    if disclosure is not None:
        provenance["disclosure"] = disclosure
    return codes, groups, provenance


async def trading_gate(day):
    sessions = await stored_calendar()
    return session_state(day, sessions)['state'] == 'open'


def summarize_round(rows, codes, received, *, receipts=None, previous=None, halts=None):
    by_code = {}
    for row in snapshot_records(rows):
        code = row['code']
        if code in codes:
            batch, batch_received = (receipts or {}).get(code, (None, received))
            metric = quote_metrics(row, received, batch_received=batch_received,
                                   previous=(previous or {}).get(code),
                                   halt_asof=(halts or {}).get(code))
            metric['batch'] = batch
            by_code[code] = metric
    received_codes = sorted(by_code)
    missing = [c for c in codes if c not in by_code]
    fresh = [c for c in received_codes if by_code[c]['source_fresh']]
    priced = [c for c in received_codes if by_code[c]['price_valid']]
    return dict(received=len(received_codes), missing=missing,
                source_fresh=len(fresh), price_valid=len(priced),
                fresh_priced_count=sum(m['fresh_priced'] for m in by_code.values()),
                fields_valid_total=sum(by_code[c]['fields_valid_count'] for c in received_codes),
                per_code=by_code)


async def _round_quotes(codes, now, cutoff):
    """Keep transport order, quotas and hard stop. No retry or extra request here."""
    rows, receipts, errors = [], {}, []
    calls = 0
    for offset in range(0, len(codes), BATCH_SIZE):
        before = now()
        if before >= cutoff:
            errors.append('deadline_exceeded')
            break
        batch = codes[offset:offset+BATCH_SIZE]
        result = await liangmai.call('market_quote_multi', {'stock_codes': ','.join(batch)},
                                     ttl=0, timeout=min(12, (cutoff-before).total_seconds()),
                                     deadline=lambda: cutoff)
        arrival = now()
        meta = result.get('_meta') or {}
        calls += meta.get('remoteCalls') or 0
        failed = [str(e) for e in meta.get('batchErrors', [])]
        if not result.get('ok') and not failed:
            failed.append(str(result.get('code')))
        errors.extend(failed)
        if result.get('ok') or result.get('code') == 'partial_data':
            for row in snapshot_records(result.get('data')):
                if row['code'] in batch:
                    rows.append(row)
                    receipts[row['code']] = (1 + offset // BATCH_SIZE, arrival)
        # Do not start more transports in a denied window, or retry bad auth.
        if {'401', '403', '429', '60036', 'token_missing', 'not_connected',
                'deadline_exceeded'} & set(failed):
            break
    partial = bool(errors) or len(receipts) != len(codes)
    return dict(ok=not partial, code='partial_data' if partial else 0,
                data=rows, _meta={'remoteCalls': calls, 'batchErrors': errors}), receipts


async def poll_round(day, codes, groups, round_no, cadence, *, clock=None, previous=None):
    now = clock or (lambda: datetime.now(SH))
    started = now()
    if started.date().isoformat() != day or not in_window(started):
        return None
    stop_at = started.replace(hour=9, minute=25, second=0, microsecond=0)
    cutoff = min(stop_at, started + timedelta(seconds=cadence))
    response, receipts = await _round_quotes(codes, now, cutoff)
    received = now()
    halts = await asyncio.to_thread(_disclosed_halts, day, received)
    summary = summarize_round(response['data'], codes, received, receipts=receipts,
                              previous=previous, halts=halts)
    rate_error = is_rate_error(response)
    timeout = is_timeout(response)
    ok = bool(response['ok'] or summary['received'])
    record = dict(round=round_no, started_at=started.isoformat(), received_at=received.isoformat(),
                  cadence=cadence, ok=ok, code=response.get('code'),
                  rate_error=rate_error, timeout=timeout, remote_calls=response['_meta']['remoteCalls'],
                  elapsed_ms=round((received-started).total_seconds()*1000),
                  received_count=summary['received'], missing=summary['missing'],
                  source_fresh=summary['source_fresh'], price_valid=summary['price_valid'],
                  fresh_priced_count=summary['fresh_priced_count'],
                  fields_valid_total=summary['fields_valid_total'])
    async with engine.begin() as c:
        inserted = await c.execute(text("""INSERT INTO wb_auction_poll_rounds
            (trade_date,round,started_at,received_at,cadence,ok,code,rate_error,timeout,
             received_count,missing_codes,source_fresh_count,price_valid_count,
             fields_valid_total,remote_calls,elapsed_ms,per_code)
            VALUES (:day,:round,:started,:received,:cadence,:ok,:code,:rate_error,:timeout,
             :received_count,CAST(:missing AS JSONB),:fresh,:priced,:fields,:calls,:elapsed,CAST(:per AS JSONB))
            ON CONFLICT (trade_date,round) DO NOTHING RETURNING round"""),
            dict(day=day, round=round_no, started=started, received=received, cadence=cadence,
                 ok=ok, code=str(response.get('code')), rate_error=rate_error,
                 timeout=is_timeout(response), received_count=summary['received'],
                 missing=json.dumps(summary['missing']), fresh=summary['source_fresh'],
                 priced=summary['price_valid'], fields=summary['fields_valid_total'],
                 calls=record['remote_calls'], elapsed=record['elapsed_ms'],
                 per=json.dumps(summary['per_code'], ensure_ascii=False)))
        if inserted.scalar() is None:
            return record
        # Keep rejected data in per_code solely for the audit. No old, late,
        # wrong-day, explicitly halted or future rows in the live quote archive.
        obs = []
        for code, m in summary['per_code'].items():
            if not m['usable']:
                continue
            stamp = quote_time(m['quote_at'])
            row = m['values']
            obs.append(dict(code=code, day=date.fromisoformat(day), stamp=stamp, seen=received,
                            price=number(row.get('p')), base=number(row.get('yc')),
                            pct=m['pct'], open=number(row.get('o')), high=number(row.get('h')),
                            low=number(row.get('l')), source='auction_poll'))
        if obs:
            await c.execute(text("""INSERT INTO wb_quote_observations
                (code,trade_date,quote_at,observed_at,price,prev_close,pct,day_open,day_high,day_low,source)
                VALUES (:code,:day,:stamp,:seen,:price,:base,:pct,:open,:high,:low,:source)
                ON CONFLICT(code,quote_at) DO NOTHING"""), obs)
    if previous is not None:
        previous.update({c: m['quote_at'] for c, m in summary['per_code'].items()
                         if m['source_advanced']})
    return record


async def run_day(day, *, clock=None):
    """One trading day's auction window. Returns the day report."""
    now_fn = clock or (lambda: datetime.now(SH))
    now = now_fn()
    if not await trading_gate(day):
        return dict(version=VERSION, day=day, state='closed', rounds=0)
    codes, groups, provenance = await frozen_universe(day)
    if not codes:
        return dict(version=VERSION, day=day, state='universe_unavailable',
                    provenance=provenance, rounds=0)
    async with engine.begin() as c:
        await c.execute(text("""INSERT INTO wb_auction_poll_days
            (trade_date,codes,groups,provenance,state,started_at)
            VALUES (:day,CAST(:codes AS JSONB),CAST(:groups AS JSONB),CAST(:prov AS JSONB),'running',:at)
            ON CONFLICT (trade_date) DO NOTHING"""),
            dict(day=day, codes=json.dumps(codes), groups=json.dumps(groups),
                 prov=json.dumps(provenance, ensure_ascii=False), at=now))
    cadence, streak, backoffs, round_no = CADENCE, 0, 0, 0
    previous = {}
    last_round_at = None
    stop_at = now.replace(hour=9, minute=25, second=0, microsecond=0)
    while True:
        now = now_fn()
        if now.date().isoformat() != day or now >= stop_at:
            break
        if not in_window(now):
            if _hm(now) < WINDOW_START:
                await _sleep(min(5, max(0.2, (datetime.combine(now.date(),
                    datetime.min.time()).replace(tzinfo=SH, hour=9, minute=15) - now).total_seconds())))
                continue
            break
        if not round_due(now, last_round_at, cadence):
            await _sleep(0.5)
            continue
        record = await poll_round(day, codes, groups, round_no+1, cadence, clock=now_fn,
                                  previous=previous)
        if record is None:
            break
        round_no += 1
        # Cadence is start-to-start, not request duration + DB write + cadence.
        # A delayed round never produces a burst of fictitious catch-up attempts.
        last_round_at = datetime.fromisoformat(record['started_at'])
        # A valid HTTP response with an empty/sparse book is a data gap.
        # Only consecutive rate/transport failures should slow the cadence.
        healthy = not record['rate_error'] and not record['timeout']
        cadence, streak, switched = next_cadence(cadence, streak, healthy)
        if switched:
            backoffs += 1
            async with engine.begin() as c:
                await c.execute(text("""UPDATE wb_auction_poll_days
                    SET backoff_count=backoff_count+1, cadence=:cadence WHERE trade_date=:day"""),
                    dict(day=day, cadence=cadence))
        # Never start a new ordinary round at/after the stop instant.
        wake = min(stop_at, last_round_at + timedelta(seconds=cadence))
        delay = (wake - now_fn()).total_seconds()
        if delay > 0:
            await _sleep(delay)
    report = await finalize(day, codes, groups, provenance, round_no, backoffs, clock=now_fn)
    return report


async def finalize(day, codes, groups, provenance, round_no, backoffs, *, clock=None):
    """Stop ordinary rounds; the final matching cross-check is independent and
    read-only against the stored 09:26 four-ranking auction evidence."""
    now_fn = clock or (lambda: datetime.now(SH))
    async with engine.begin() as c:
        await c.execute(text("""UPDATE wb_auction_poll_days
            SET state='stopped', stopped_at=:at, rounds=:rounds, backoff_count=:backoffs
            WHERE trade_date=:day"""),
            dict(day=day, at=now_fn(), rounds=round_no, backoffs=backoffs))
    verification = await verify_final(day, codes)
    # The official match price usually lands after the close, so this half is
    # independent of the in-window check: without official data it reports
    # 'official_missing' and is re-runnable later (POST .../final-check).
    official = await verify_official_close(day, codes)
    async with engine.begin() as c:
        await c.execute(text("""UPDATE wb_auction_poll_days
            SET final_verification=CAST(:v AS JSONB), official_verification=CAST(:o AS JSONB)
            WHERE trade_date=:day"""),
            dict(day=day, v=json.dumps(verification, ensure_ascii=False),
                 o=json.dumps(official, ensure_ascii=False)))
    return dict(version=VERSION, day=day, state='stopped', codes=len(codes),
                groups={k: len(v) for k, v in groups.items()}, provenance=provenance,
                rounds=round_no, backoff_count=backoffs,
                final_verification=verification, official_verification=official)


def compare_final(codes, last_prices, evidence_payload, day):
    """Pure comparison used by both checks, so the ordinary-window verification
    and the post-close official check can never diverge. Returns real counts:
    'comparable' is the number of codes priced on BOTH sides, never len(codes)."""
    from app.services.auction_evidence import merge_rankings
    results, fetched = {}, {}
    for api, payload in (evidence_payload or {}).items():
        results[api] = dict(ok=payload.get('status') == 'ready', data=payload.get('payload'))
        fetched[api] = payload.get('fetched_at').isoformat() if payload.get('fetched_at') else None
    if not results:
        return dict(state='evidence_missing', checked=0, comparable=0, requested=len(codes),
                    note='竞价证据尚未入库；核验待证据到位后独立执行，不以普通轮补造。')
    merged = merge_rankings(results, day)
    auction_prices, price_key_hits = {}, {}
    for row in merged.get('data', []):
        code = str(row.get('code'))
        for key in PRICE_KEYS:
            if key in row and row.get(key) not in (None, ''):
                v = number(row.get(key))
                if v is not None and v > 0:
                    auction_prices[code] = v
                    price_key_hits[key] = price_key_hits.get(key, 0) + 1
                    break
    rows_without_price = [str(r.get('code')) for r in merged.get('data', [])
                          if str(r.get('code')) not in auction_prices]
    matched, mismatched, absent = [], [], []
    for code in codes:
        last = last_prices.get(code)
        if last is not None:
            last = float(last)          # numeric column arrives as Decimal
        final = auction_prices.get(code)
        if last is None or final is None:
            absent.append(dict(code=code, last_poll=last, auction_match=final,
                               reason='no_match_price' if last is not None else
                                      ('no_poll_price' if final is not None else 'both_missing')))
        elif abs(last - final) <= max(0.001, final * 1e-6):
            matched.append(code)
        else:
            mismatched.append(dict(code=code, last_poll=last, auction_match=final,
                                   diff=round(last - final, 4)))
    comparable = len(matched) + len(mismatched)
    coverage = merged.get('_meta', {}).get('coverage') or {}
    dec11 = dict(rank_rows=len(merged.get('data', [])),
                 rank_rows_with_price=len(auction_prices),
                 rank_rows_without_price=len(rows_without_price),
                 requested=len(codes), comparable=comparable,
                 matched=len(matched), mismatched=len(mismatched), absent=len(absent))
    return dict(state='verified' if comparable else 'no_comparable_prices',
                evidence_fetched_at=fetched, coverage=coverage,
                requested=len(codes), comparable=comparable, checked=comparable,
                matched=len(matched), mismatched=mismatched, absent=absent,
                price_columns_used=price_key_hits, rows_without_price=rows_without_price,
                diagnostic=dec11,
                note='最终撮合价取自四榜竞价证据（独立只读核验）；checked=真实可比对数'
                     '（两边都有价才计入）；缺价按 code+reason 明示，不以 len(codes) 充数。')


async def verify_final(day, codes):
    """Independent final-match check: compare the last polled price per code
    with the stored opening-auction ranking evidence (09:26 collect). This
    issues NO new provider request; missing evidence is reported, not fetched."""
    async with engine.connect() as c:
        last_prices = dict((await c.execute(text("""
            SELECT DISTINCT ON (code) code, price FROM wb_quote_observations
            WHERE trade_date=:day AND source='auction_poll'
            ORDER BY code, quote_at DESC"""), {'day': date.fromisoformat(day)})).all())
        ev_rows = (await c.execute(text("""
            SELECT api, payload, fetched_at, status FROM wb_evidence
            WHERE trade_date=:day AND api LIKE 'auction_rank:%'"""), {'day': day})).mappings().all()
    return compare_final(codes, last_prices, {r['api'].split(':', 1)[1]: dict(
        status=r['status'], payload=r['payload'], fetched_at=r['fetched_at']) for r in ev_rows}, day)


async def verify_official_close(day, codes):
    """Post-close official cross-check. The 09:26 auction snapshot carries no
    match price in this environment (only qczf/qccje/qcwtje/openAmt), so the
    independent check runs after the close against the day's 15:00 daily bar
    (open = the official opening-auction match). Ordinary rounds still never
    start at/after 09:25 and this path issues no request inside the window."""
    async with engine.connect() as c:
        last_prices = dict((await c.execute(text("""
            SELECT DISTINCT ON (code) code, price FROM wb_quote_observations
            WHERE trade_date=:day AND source='auction_poll'
            ORDER BY code, quote_at DESC"""), {'day': date.fromisoformat(day)})).all())
        rows = (await c.execute(text("""
            SELECT code, open, close, amount FROM daily_kline
            WHERE trade_date=:day"""), {'day': day})).mappings().all()
    # daily_kline.open is the official opening price = the opening-auction match.
    official = {str(r['code']): number(r['open']) for r in rows if number(r['open'])}
    if not official:
        return dict(state='official_missing', checked=0, comparable=0, requested=len(codes),
                    note='当日官方开盘（撮合）价尚未入库；核验待数据到位后独立执行，不以普通轮补造。')
    same = [c for c in codes if last_prices.get(c) is not None
            and official.get(c) is not None
            and abs(float(last_prices[c]) - official[c]) <= max(0.001, official[c] * 1e-6)]
    diff = [dict(code=c, last_poll=float(last_prices[c]), official_open=official[c])
            for c in codes if last_prices.get(c) is not None and official.get(c) is not None
            and abs(float(last_prices[c]) - official[c]) > max(0.001, official[c] * 1e-6)]
    absent = [dict(code=c, last_poll=(float(last_prices[c]) if last_prices.get(c) is not None else None),
                   official_open=official.get(c)) for c in codes
              if last_prices.get(c) is None or official.get(c) is None]
    comparable = len(same) + len(diff)
    return dict(state='verified' if comparable else 'no_comparable_prices',
                source='daily_kline(open=官方开盘撮合价)', data_day=day,
                requested=len(codes), comparable=comparable, checked=comparable,
                matched=len(same), mismatched=diff, absent=absent,
                note='盘后用当日官方开盘价独立核对；checked=真实可比对数，缺价按 code 明示。')


async def _local_review(day, now, section):
    """Independent of the recorded stop result and every ordinary poll."""
    global _verified_day
    try:
        from app.services.auction_recheck import report as recheck
        result = await recheck(day, now, section=section)
        if result.get('state') == 'closed':
            return
        final = result.get('delayed_verification', {})
        if final.get('state') == 'verified':
            _verified_day = day
        # Persist only the audit line in the existing journal. Keep the full
        # evidence reproducible via the local diagnostic, not an order input.
        LOGGER.warning('auction_recheck %s', json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        LOGGER.warning('auction_recheck day=%s section=%s failed=%s', day, section, type(exc).__name__)


def _schedule_review(now, day):
    global _review_task, _review_slot
    if now.weekday() >= 5 or (_review_task and not _review_task.done()):
        return
    hm = _hm(now)
    if '09:05:00' <= hm < '09:15:00':
        # One preflight, then a last pass immediately before the auction.
        section, slot = 'preopen', (day, 'last' if hm >= '09:14:30' else 'early')
    elif '09:26:00' <= hm < '09:30:00' and _verified_day != day:
        section, slot = 'final', (day, now.minute, now.second // CADENCE)
    else:
        return
    if _review_slot != slot:
        _review_slot = slot
        _review_task = asyncio.create_task(_local_review(day, now, section))


def trigger(now=None):
    """Called by the shared 15s collection clock; starts at most one day task."""
    global _task
    now = now or datetime.now(SH)
    day = now.date().isoformat()
    if not in_window(now):
        _schedule_review(now, day)
        return
    if _task is not None and not _task.done():
        return
    if _day_state.get(day) == 'started':
        return
    _day_state.clear()
    _day_state[day] = 'started'
    _task = asyncio.create_task(_guarded(day))


async def _guarded(day):
    try:
        await run_day(day)
    except Exception:
        LOGGER.exception('Auction poll day %s failed', day)
        async with engine.begin() as c:
            await c.execute(text("UPDATE wb_auction_poll_days SET state='failed' WHERE trade_date=:day"),
                            {'day': day})


async def stop():
    global _task, _review_task, _review_slot
    for task in (_task, _review_task):
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    _task = _review_task = _review_slot = None


async def report(day=None):
    day = day or datetime.now(SH).date().isoformat()
    async with engine.connect() as c:
        d = (await c.execute(text('SELECT * FROM wb_auction_poll_days WHERE trade_date=:day'),
                             {'day': day})).mappings().first()
        rounds = (await c.execute(text("""SELECT round,started_at,received_at,cadence,ok,code,
            rate_error,timeout,received_count,source_fresh_count,price_valid_count,
            fields_valid_total,remote_calls,
            (SELECT count(*) FROM jsonb_each(per_code) m
             WHERE m.value->>'source_fresh'='true' AND m.value->>'price_valid'='true')
             AS fresh_priced_count FROM wb_auction_poll_rounds
            WHERE trade_date=:day ORDER BY round"""), {'day': day})).mappings().all()
    return dict(version=VERSION, day=day,
                day_state=dict(d) if d else None, rounds=[dict(r) for r in rounds])
