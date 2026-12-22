"""Read-only sector history. Membership is always resolved inside one trade date.

The sample is the union of dated stock pools, never the current security master.
This retrospective view includes the arrival times of late member archives and
must not be used as a point-in-time input to a trading decision.
"""
import asyncio
from collections import defaultdict
from datetime import date, datetime
from statistics import median

from pydantic_core import from_json
from sqlalchemy import text

from app.chart_feed.cache import ttl_singleflight
from app.chart_feed.market_snapshots import SnapshotStore
from app.chart_feed.panel_windows import row_time
from app.chart_feed.sector_members import POOLS, _archive
from app.database import engine
from app.liangmai.parsing import number, records, source_date
from app.services import concept_receipts as concepts
from app.services.data_evidence import SH, quote_time
from app.services.market_mood import height
from app.services.market_panels import CAPITAL_AMOUNT, CAPITAL_RATE, monitor_code, stock_amount_ranking
from app.services.market_session import session_state, stored_calendar

LIMIT, BROKEN, STRONG = POOLS
AUCTION = 'auction_morning_sector_pro'
TAG = 'sector_of_stock:'
SCOPE = {
    'industry': '当日涨停、炸板、强势池去重 · 按当日行业',
    'concept': '量脉当日概念回执 · 多概念可重叠',
    'concept_ths': '同花顺当日反查 · 仅 885/886 概念，单独排名',
    'concept_prior': '旧版量脉成分与当日股池的交集 · 不计当日核验',
    'auction': '竞价原榜 · 个股为该日板块成员与三股池交集',
}

# wb_evidence can be overwritten by a later refresh. Bind the immutable receipts
# to the same Shanghai business date, taking the first post-match auction list.
RECEIPTS = text("""
    SELECT trade_date, api, fetched_at, payload::text FROM (
        SELECT DISTINCT ON (trade_date, api) trade_date, api, fetched_at, payload
        FROM wb_evidence_history
        WHERE trade_date = ANY(CAST(:days AS text[])) AND status='ready'
          AND (api = ANY(CAST(:apis AS text[])) OR api LIKE 'sector_of_stock:%')
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date::text = trade_date
          AND fetched_at <= CURRENT_TIMESTAMP
          AND (api != :auction OR
               (fetched_at AT TIME ZONE 'Asia/Shanghai')::time >= TIME '09:25'
               AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::time < TIME '09:30')
        ORDER BY trade_date, api, CASE WHEN api=:auction THEN fetched_at END,
                 fetched_at DESC, id DESC
    ) same_day
""")


def _flows(snapshot, day, members):
    """Use constituent amounts from a single dated snapshot, not multi-day sector totals."""
    if not snapshot:
        return {}
    for source in (CAPITAL_AMOUNT, CAPITAL_RATE):
        rows, receipt = snapshot.sources.get(source, ([], None))
        received = quote_time(receipt)
        # The archive can be collected later. The quote itself must be on day;
        # surface both timestamps rather than shift the observation backwards.
        if not received or received > datetime.now(SH):
            continue
        valid = []
        for r in records(rows):
            if r.get('dm') not in members or not r.get('mc'):
                continue
            at = row_time(r)
            if at and at.date().isoformat() == day and at <= received and number(r.get('zljlr', r.get('jlr'))) is not None:
                valid.append({**r, 't': at.isoformat()})
        if valid:
            ranked, _ = stock_amount_ranking(valid, source)
            return {r['code']: dict(net_inflow=r['net_inflow'], flow_at=r['source_at'],
                                    flow_change_pct=r['change_pct'], flow_received_at=received.isoformat(),
                                    flow_source=source) for r in ranked}
    return {}


def _stocks(sources):
    # One quote per code even if, e.g., a limit-up also appears in strong.
    stocks = {}
    industries = defaultdict(set)
    for source in (LIMIT, BROKEN, STRONG):
        for row in sources.get(source, []):
            code = monitor_code(row.get('dm'))
            if not code:
                continue
            if industry := str(row.get('hy') or '').strip():
                industries[code].add(industry)
            if code in stocks:
                continue
            amount = number(row.get('cje'))
            stocks[code] = dict(
                code=code, name=row.get('mc') or code,
                # The broken-board API's zf is amplitude, not price change.
                change_pct=number(row.get('zdf' if source == BROKEN else 'zf')),
                turnover=amount if amount is not None and amount >= 0 else None,
                limit_up=source == LIMIT if LIMIT in sources else None,
                broken=source == BROKEN if BROKEN in sources else None,
                limit_height=height(row) if source == LIMIT else None,
                net_inflow=None, flow_at=None)
    for code, names in industries.items():
        if len(names) == 1:
            stocks[code]['industry'] = next(iter(names))
    return stocks


def _read_local(days, rows, store):
    by_day = defaultdict(dict)
    stamps = defaultdict(dict)
    for day, api, received, raw in rows:
        at = quote_time(received)
        if not at or at.date().isoformat() != day or not raw:
            continue
        if api == AUCTION and not ('09:25' <= at.strftime('%H:%M') < '09:30'):
            continue
        payload = records(from_json(raw, cache_strings=False))
        matched = [r for r in payload if all(source_date(r[k]) == day
                   for k in ('date', 'trade_date', 'tradeDate') if r.get(k))]
        if matched:
            by_day[day][api] = matched
            stamps[day][api] = at.isoformat()
    sessions = {}
    for day in days:
        sources = by_day[day]
        stocks = _stocks(sources)
        if stocks:
            for code, flow in _flows(store.read('capital-flow', day), day, stocks).items():
                stocks[code].update(flow)
        sessions[day] = (sources, stamps[day], stocks, _archive(store, day) if AUCTION in sources else {})
    return sessions


@ttl_singleflight(seconds=60, maxsize=3)
async def _sessions(days):
    async with engine.connect() as conn:
        rows = (await conn.execute(RECEIPTS, dict(days=list(days), apis=[*POOLS, AUCTION], auction=AUCTION))).all()
    return await asyncio.to_thread(_read_local, days, rows, SnapshotStore())


def _sample(rows):
    limit = [r for r in rows if r['limit_up']]
    heights = [r['limit_height'] for r in limit]
    prices = [r['change_pct'] for r in rows if r['change_pct'] is not None]
    flow_at = max((r['flow_at'] for r in rows if r['flow_at']), default=None)
    flows = [r for r in rows if r['net_inflow'] is not None and r['flow_at'] == flow_at]
    flow_prices = [r['flow_change_pct'] for r in flows if r.get('flow_change_pct') is not None]
    amounts = [r['turnover'] for r in rows if r['turnover'] is not None]
    ladder = None
    if rows and rows[0]['limit_up'] is not None and None not in heights:
        ladder = [heights.count(h) for h in (1, 2, 3)] + [sum(h >= 4 for h in heights)]
    return dict(
        count=len(rows) or None, up_pct=round(100 * sum(p > 0 for p in prices) / len(prices), 2) if prices else None,
        change_pct=round(median(prices), 3) if prices else None, price_count=len(prices),
        turnover=round(sum(amounts), 2) if amounts else None, turnover_count=len(amounts),
        limit_up=len(limit) if rows and rows[0]['limit_up'] is not None else None,
        broken=sum(r['broken'] for r in rows) if rows and rows[0]['broken'] is not None else None,
        height=max(heights, default=0) if ladder else None, ladder=ladder,
        net_inflow=round(sum(r['net_inflow'] for r in flows), 2) if flows else None,
        flow_count=len(flows), flow_days=1 if flows else None,
        flow_at=flow_at, flow_change_pct=round(median(flow_prices), 3) if flows and len(flows) == len(flow_prices) else None,
        flow_received_at=flows[0]['flow_received_at'] if flows else None,
        flow_source=flows[0]['flow_source'] if flows else None,
    )


def _leaders(rows):
    leaders = sorted(rows, key=lambda r: (-(r['limit_height'] or 0),
                     -(r['change_pct'] if r['change_pct'] is not None else float('-inf')),
                     -(r['turnover'] or 0), r['code']))[:6]
    if len(rows) > 6:
        biggest = max(rows, key=lambda r: r['turnover'] or 0)
        if biggest['turnover'] and biggest not in leaders:
            leaders[-1] = biggest
    return leaders


def _frame(day, kind, session, directory=None):
    sources, stamps, stocks, archive = session
    names, receipts, auction = {}, {}, {}
    groups = defaultdict(set)
    pool_at = max((stamps[p] for p in POOLS if p in stamps), default=None)
    if kind == 'auction':
        for r in sources.get(AUCTION, []):
            key = str(r.get('bkCode') or '')
            if r.get('date') != day or not key or not r.get('bkName') or number(r.get('jjzf')) is None:
                continue
            names[key] = r['bkName']
            auction[key] = number(r['jjzf'])
            a = archive.get(key)
            if a and a['day'] == day and a.get('complete'):
                groups[key].update(r['code'] for r in a['items'] if r.get('code') in stocks)
                receipts[key] = a['received_at']
    elif LIMIT not in sources:
        # The primary sort key is unknown. Missing limit data cannot mean zero.
        return {}
    elif kind == 'industry':
        for code, stock in stocks.items():
            if key := stock.get('industry'):
                names[key] = key
                groups[key].add(code)
                receipts[key] = pool_at
    else:
        for code, key, name, at in concepts.memberships(
                day, sources, stamps, stocks, kind, directory or concepts.root()):
            names[key] = name
            groups[key].add(code)
            receipts[key] = max(at, receipts.get(key, ''))

    boards = []
    sample_size = len(set().union(*groups.values())) if receipts and stocks else None
    for key, name in names.items():
        members = [stocks[c] for c in sorted(groups[key])]
        metrics = _sample(members)
        if kind == 'auction':
            metrics['change_pct'] = auction[key]
        partial = (not members or not all(p in sources for p in POOLS)
                   or kind.startswith('concept') and sample_size != len(stocks))
        boards.append(dict(day=day, key=key, name=name, **metrics, leaders=_leaders(members),
                           sample_size=sample_size, pool_size=len(stocks) or None, board_count=len(names),
                           status='partial' if partial else 'ready', membership_at=receipts.get(key),
                           pool_at=pool_at, received_at=stamps.get(AUCTION) if kind == 'auction'
                           else max(pool_at, receipts[key])))
    if kind == 'auction':
        boards.sort(key=lambda r: (-r['change_pct'], r['key']))
    else:
        boards.sort(key=lambda r: (-r['limit_up'], -(r['turnover'] or 0), r['key']))
    return {r['key']: dict(r, rank=i) for i, r in enumerate(boards, 1)}


def _point(day, frame, key, previous):
    if key not in frame:
        return dict(_sample([]), day=day, rank=None, rank_delta=None, signals=[], leaders=[],
                    status='not_listed' if frame else 'missing', received_at=None, membership_at=None)
    point = frame[key]
    delta = previous['rank'] - point['rank'] if previous else None
    signals = []
    if delta:
        signals.append(f"名次{'上升' if delta > 0 else '回落'} {abs(delta)} 位")
    if previous and None not in (previous['broken'], point['broken']) and point['broken'] > previous['broken']:
        signals.append('炸板增加')
    # Divergence requires the price and the flow at the same instant. A late
    # receipt does not turn a 10:18 stock flow into a close-of-day observation.
    if point['count'] and point['flow_count'] == point['count'] and point['flow_change_pct']:
        if point['net_inflow'] * point['flow_change_pct'] < 0:
            signals.append('资金时点上涨流出' if point['flow_change_pct'] > 0 else '资金时点下跌流入')
    return dict(point, rank_delta=delta, signals=signals)


def _result(day, window, kind, key, days, sessions):
    frames = [_frame(d, kind, sessions[d]) for d in days]
    missing = [d for d, f in zip(days, frames) if not f]
    gaps = []
    if len(days) < window:
        gaps.append('交易日历不足' if days else '所选日期不是已确认的交易日')
    if missing:
        gaps.append(f'{len(missing)} 日无可核验排名')
    items = []
    latest = {k: row for f in frames for k, row in f.items()}
    for k, row in latest.items():
        history = [f[k]['rank'] if k in f else None for f in frames]
        streak = 0
        for rank in reversed(history):
            if rank is None or rank > 10:
                break
            streak += 1
        appearances = sum(r is not None and r <= 10 for r in history)
        current = frames[-1].get(k) or dict(_sample([]), status='not_listed' if frames[-1] else 'missing')
        summary = {field: v for field, v in current.items() if field not in ('leaders', 'ladder', 'day', 'key', 'name')}
        summary.update(rank=history[-1], rank_delta=history[-2] - history[-1]
                       if len(history) > 1 and history[-1] and history[-2] else None)
        items.append(dict(key=k, name=row['name'], **summary, last_seen=row['day'],
                          history=history, appearances=appearances, streak=streak))
    items.sort(key=lambda item: (item['rank'] or 99999, -item['appearances'], item['key']))
    selected = None
    if items:
        choice = key.strip() if key else items[0]['key']
        if choice not in latest:
            matches = [item['key'] for item in items if item['name'] == choice]
            choice = matches[0] if len(matches) == 1 else None
        if choice:
            points = [_point(d, f, choice, frames[i-1].get(choice) if i else None)
                      for i, (d, f) in enumerate(zip(days, frames))]
            selected = dict(key=choice, name=latest[choice]['name'], points=points, **{
                field: points[-1][field] for field in ('leaders', 'ladder', 'signals')})
        else:
            gaps.append('所选板块无唯一历史记录')
        items = [r for r in items if (r['rank'] and r['rank'] <= 30) or r['appearances'] or r['key'] == choice]
    partial = sum(bool(f) and any(r['status'] == 'partial' for r in f.values()) for f in frames)
    if partial:
        gaps.append(f'{partial} 日仅部分股池或成员可核验')
    coverage = []
    for d, frame in zip(days, frames):
        first = next(iter(frame.values()), {})
        coverage.append(dict(day=d, sample_size=first.get('sample_size'), pool_size=len(sessions[d][2]) or None,
                             board_count=len(frame), mapped_boards=sum(r['membership_at'] is not None for r in frame.values())))
    return dict(day=day, window=window, kind=kind, unit='元', days=days, covered_days=len(days) - len(missing),
                coverage=coverage,
                sample_days=sum(any(r['count'] for r in f.values()) for f in frames),
                flow_available_days=sum(any(r['flow_count'] for r in f.values()) for f in frames),
                status='missing' if not items else 'partial' if gaps else 'ready', gaps=gaps, missing_days=missing,
                scope=SCOPE[kind], rank_by='竞价涨幅' if kind == 'auction' else '涨停数、样本成交额',
                items=items, selected=selected)


async def concept_evidence(day: str):
    sessions = await _sessions((day,))
    return await asyncio.to_thread(concepts.explain, day, sessions[day], concepts.root())


async def report(day: str, window: int = 10, kind: str = 'industry', key: str | None = None):
    if kind not in SCOPE or window not in (5, 10, 20):
        raise ValueError('未知板块类型或窗口')
    calendar = await stored_calendar()
    days = []
    if day <= datetime.now(SH).date().isoformat() and session_state(day, calendar)['is_trade_day']:
        days = sorted({d for d in calendar if d <= day and date.fromisoformat(d).weekday() < 5})[-window:]
    sessions = await _sessions(tuple(days)) if days else {}
    return await asyncio.to_thread(_result, day, window, kind, key, days, sessions)
