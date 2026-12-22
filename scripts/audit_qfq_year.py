"""Measure actual YTD price bars against a dated roster and its prior trading session."""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time
import json
from pathlib import Path
import sqlite3

from pydantic_core import from_json
from sqlalchemy import text

from audit_qfq_rebuild import SH, atomic_file, daily, dated_directory, engine, stored_calendar
from app.chart_feed.listing_dates import listed_at
from app.services.quote_calibrate import candidates


def sample_status(code, bars, days):
    listing = listed_at(code)
    applicable = [d for d in days if not listing or d >= listing]
    missing = [d for d in applicable if d not in bars]
    return dict(code=code, listing=listing, expected=len(applicable), actual=len(applicable) - len(missing),
                missing_price_days=missing, latest=max(bars, default=None), latest_day_present=days[-1] in bars)


def coverage(codes, present):
    missing = sorted(set(codes) - present)
    return dict(matched=len(codes) - len(missing), denominator=len(codes), missing_codes=missing)


async def day_scope(day, previous, orders):
    roster_at, stocks = await dated_directory(day)
    pool, _ = await candidates(datetime.combine(date.fromisoformat(day), time(15), SH), previous)
    positions = Counter()
    for order in orders:
        if order['at'][:10] <= day:
            positions[order['code']] += order['shares'] * (1 if order['side'] == 'buy' else -1)
    if any(n < 0 for n in positions.values()):
        raise ValueError(f'Negative reconstructed holding on {day}')
    return dict(roster_at=roster_at, market=set(stocks), candidates=pool,
                holdings={c: n for c, n in positions.items() if n})


def long_queue_status(output, end):
    plan_path = output.parent / 'long-plan.json'
    progress = output.parent / 'progress.sqlite3'
    if not plan_path.is_file() or not progress.is_file():
        return dict(status='pending', reason='等待队列计划')
    plan = json.loads(plan_path.read_bytes())
    with closing(sqlite3.connect(progress.as_uri() + '?mode=ro', uri=True)) as conn:
        states = dict(conn.execute("SELECT code,status FROM jobs WHERE dataset='long_qfq_revision' AND end=?", (end,)))
    groups = defaultdict(Counter)
    for code in plan['eligible']:
        exchange = 'SH' if code.startswith(('60', '68')) else 'SZ' if code.startswith(('00', '30')) else 'BJ'
        groups[exchange][states.get(code, 'pending')] += 1
    result = {ex: dict(total=sum(counts.values()), counts=dict(counts)) for ex, counts in groups.items()}
    result.update(universe=plan['universe'], no_matching_archive=len(plan['without_archive']), plan_version=plan.get('schema_version'))
    return result


async def measure(end, output):
    all_days = sorted({d for d in await stored_calendar() if d <= end})
    calendar = [d for d in all_days if d[:4] == end[:4]]
    if len(all_days) < 3 or not calendar or calendar[-1] != end:
        raise ValueError('Calendar does not cover requested trading day and its previous two sessions')
    async with engine.connect() as conn:
        orders = await conn.scalar(text("SELECT state->'orders' FROM wb_sim_account WHERE id=1"))
    if orders is None:
        raise ValueError('Simulation account order ledger unavailable')
    scopes = {day: await day_scope(day, previous, orders) for previous, day in zip(all_days[-3:], all_days[-2:])}
    latest = scopes[end]
    monitored = set(latest['candidates']) | latest['holdings'].keys()
    cohort = latest['market']
    listings = {code: listed_at(code) for code in cohort}
    prices, present = defaultdict(set), defaultdict(set)
    observed, before_listing = Counter(), Counter()
    year = set(calendar)
    relevant = set.union(*(s['market'] | set(s['candidates']) | s['holdings'].keys() for s in scopes.values()))
    uri = (daily.ROOT / 'daily_unified.sqlite3').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for code, payload in db.execute("SELECT code,payload FROM series WHERE adjustment='f'"):
            if code not in relevant:
                continue
            days = {b['t'] for b in from_json(payload, cache_strings=False) if (b.get('c') or 0) > 0}
            for session in scopes.keys() & days:
                present[session].add(code)
            if code in monitored:
                prices[code] = days & year
            if code in cohort:
                listing = listings[code]
                for d in days & year:
                    if listing and d < listing:
                        before_listing[d] += 1
                    else:
                        observed[d] += 1
    monthly = defaultdict(lambda: dict(sessions=0, expected_code_days=0, actual_code_days=0))
    listing_counts = Counter(listings.values())
    current_month = {}
    for d in calendar:
        expected = sum(n for listing, n in listing_counts.items() if not listing or listing <= d)
        if d[:7] == end[:7]:
            current_month[d] = dict(matched=observed[d], denominator=expected)
        slot = monthly[d[:7]]
        slot['sessions'] += 1
        slot['expected_code_days'] += expected
        slot['actual_code_days'] += observed[d]
    for slot in monthly.values():
        expected = slot['expected_code_days']
        slot['pct'] = round(100 * slot['actual_code_days'] / expected, 2) if expected else None
    recent_days = {
        d: dict(roster_at=s['roster_at'], market=coverage(s['market'], present[d]),
                candidates=coverage(s['candidates'], present[d]), holdings=coverage(s['holdings'], present[d]),
                closing_shares=s['holdings']) for d, s in scopes.items()
    }
    result = dict(status='ready', measured_at=datetime.now(SH).isoformat(), through=end, roster_at=latest['roster_at'],
                  roster_count=len(cohort), calendar_first=calendar[0], sessions=len(calendar),
                  method='月表固定为期末名册，剔除有证据的上市前日期。近两日各用当日名册、候选和收盘持仓。仅计主表实际正收盘价，不扣未经证实的停牌。',
                  months=monthly, current_month_by_session=current_month, latest_with_price=recent_days[end]['market']['matched'],
                  conflicting_pre_ipo_price_days=sum(before_listing.values()), recent_days=recent_days,
                  candidates=[sample_status(c, prices[c], calendar) for c in latest['candidates']],
                  closing_holdings=[dict(**sample_status(c, prices[c], calendar), shares=n) for c, n in latest['holdings'].items()],
                  long_history=long_queue_status(output, end))
    for dest in {output, daily.ROOT / 'history_repair/qfq-coverage.json'}:
        with atomic_file(dest) as tmp:
            tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    for d, s in recent_days.items():
        print(d, *(f"{group}={s[group]['matched']}/{s[group]['denominator']}" for group in ('market', 'candidates', 'holdings')), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--end', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(measure(args.end, args.output))
