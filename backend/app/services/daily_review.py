"""Dated, read-only debrief. Never use later closes to recreate an entry."""
import asyncio
from collections import Counter
from datetime import date, datetime, timedelta
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from sqlalchemy import text
from app.database import engine
from app.services.data_evidence import SH, quote_time
from app.services import market_session, paper_account, candidate_basis, holdout_comparison
from app.chart_feed.local_daily import _unified
from app.chart_feed.market_snapshots import SnapshotStore
from app.services.dynamic_entry import STRATEGY

FIELDS = ('at', 'code', 'name', 'action', 'side', 'shares', 'price', 'reason', 'fees',
          'pnl', 'cash_after', 'position_id', 'signal_id', 'quote_at')
CLOSE = '15:00'


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _same_day(value, day):
    stamp = quote_time(value)
    return bool(stamp and stamp.date().isoformat() == day)


def _event(kind, at, label, reason):
    return dict(kind=kind, at=quote_time(at).astimezone(SH).isoformat(), label=label, reason=reason)


def _fill(order):
    result = {k: order.get(k) for k in FIELDS}
    bar = ((order.get('evidence') or {}).get('gate') or {}).get('bar') or {}
    # A bar close is a reference only. A missing simulated order has no order price.
    result.update(trigger_bar_close=bar.get('c'), order_price=order.get('order_price'))
    return result


async def _signals(day):
    async with engine.connect() as conn:
        return (await conn.execute(text("""
            SELECT id,code,name,created_at,evidence FROM wb_paper_signals
            WHERE trade_date=:day AND strategy=:strategy ORDER BY id
        """), dict(day=day, strategy=STRATEGY))).mappings().all()


def _summarize(day, signals, account):
    daily = next((x for x in account.get('days', []) if x.get('day') == day), {})
    health = next((x for x in account.get('execution_health', []) if x.get('day') == day), {})
    decisions = {str(x.get('signal_id')): x for x in daily.get('decisions', [])}
    orders = [_fill(x) for x in account.get('orders', []) if _same_day(x.get('at'), day)]
    orders.sort(key=lambda r: r['at'])
    rows = []
    for signal in signals:
        code, key = signal['code'], str(signal['id'])
        e = signal['evidence'] or {}
        item = e.get('row') or {}
        if item.get('code', code) != code or not _same_day(signal['created_at'], day):
            continue
        d = decisions.get(key, {})
        if d.get('code', code) != code:
            d = {}
        outcome = d.get('decision_outcome') or {}
        kind = outcome.get('kind', 'unknown')
        buy = next((o for o in orders if str(o['signal_id']) == key and
                    o['code'] == code and o['side'] == 'buy'), None)
        if buy:
            kind = 'bought'
        elif kind == 'bought':
            kind = 'unknown'
        reason = (buy or {}).get('reason') or outcome.get('reason') or '当日未留判定凭据'
        if kind == 'unknown' and outcome.get('kind') == 'bought':
            reason = '未核对到同股同信号买单'
        created = quote_time(signal['created_at']).isoformat()
        source = '盘中强势' if e.get('origin') == 'intraday-strength-v1' else '前晚观察' if e.get('previous_date') else '当日跟踪'
        evidence = [r for r in item.get('reasons') or [] if isinstance(r, str)]
        if not evidence and source == '盘中强势' and _finite(item.get('pct_chg')):
            evidence.append(f"入池涨幅 {item['pct_chg']:+.2f}%")
        events = []
        if e.get('previous_date') and _same_day(e.get('source_frozen_at'), e['previous_date']):
            events.append(_event('watch', e['source_frozen_at'], '观察名单', ' · '.join(evidence)))
        events.append(_event('track', created, source, ' · '.join(evidence) or '未留逐项入选依据'))
        at = outcome.get('as_of')
        if not _same_day(at, day):
            at = None
        if at:
            events.append(_event('gate', at, '入场核验', reason))
        if buy:
            for fill in orders:
                if fill is buy or (buy['position_id'] is not None and fill['position_id'] == buy['position_id']
                                   and fill['code'] == code and fill['at'] >= buy['at']):
                    events.append(_event('fill', fill['at'], '模拟买入' if fill['side']=='buy' else '模拟卖出',
                                         f"{fill['price']} 元 × {fill['shares']} 股"))
        events.sort(key=lambda ev: quote_time(ev['at']))
        rows.append(dict(signal_id=signal['id'], code=code, name=signal['name'], industry=item.get('industry'),
                         source=source, selected_at=created, source_at=item.get('source_at'),
                         evidence=evidence, kind=kind, reason=reason, decision_at=at,
                         raw_state=d.get('state'), closed=bool(outcome.get('closed')),
                         buy=buy, events=events))
    fields = ('rounds','triggered','market_data_rounds','market_weak_rounds','market_pass_rounds')
    portfolio = {k: daily.get(k) for k in ('asof','equity','cash','market_value','positions',
                                           'daily_pnl','status','buys','sells','confirmed')}
    return dict(day=day, items=rows, breakdown=dict(Counter(x['kind'] for x in rows)),
                closed=sum(x['closed'] for x in rows),
                raw_waiting=sum(x['raw_state']=='waiting' for x in rows),
                health={k:health.get(k) for k in fields}, account=portfolio, orders=orders)


async def _round_details(day, rows):
    """Join on the exact reviewed round and signal, never on latest market state."""
    wanted = {(str(r['signal_id']), r['code'], r['decision_at']):r for r in rows if r['decision_at']}
    if not wanted:
        return
    async with engine.connect() as conn:
        details = (await conn.execute(text("""
            SELECT payload->>'asof' AS stamp, payload->'market' AS market,
                   d->>'signal_id' AS signal_id, d->>'code' AS code,
                   d->'bar_count' AS n, d->'signal_bar'->>'t' AS bar_at,
                   d->'signal_bar'->'c' AS price, d->'signal_bar'->>'source' AS source,
                   d->>'entry_stage' AS stage
            FROM wb_sim_audit CROSS JOIN LATERAL jsonb_array_elements(payload->'decisions') AS d
            WHERE day=:day AND payload->>'asof'=ANY(CAST(:times AS text[]))
            ORDER BY id
        """), dict(day=day, times=list({k[2] for k in wanted})))).mappings().all()
    for detail in details:
        row = wanted.get((detail['signal_id'],detail['code'],detail['stamp']))
        if not row:
            continue
        m = detail['market'] or {}
        row['round'] = dict(bar_count=detail['n'], bar_at=detail['bar_at'], stage=detail['stage'],
                            bar_close=detail['price'], source=detail['source'], sample=m.get('sample'),
                            breadth_pct=m.get('breadth_pct'), allowed=m.get('allowed'),
                            data_issue=m.get('data_issue'),market_at=m.get('snapshot_updated_at'))


async def decision_report(day, *, details=True):
    signals, account = await asyncio.gather(_signals(day), paper_account.report(day,compact=True))
    result = _summarize(day, signals, account)
    if details:
        await _round_details(day, result['items'])
    return result


def _next_close(code, start, end):
    # Two closes must be from the same compatible forward-adjusted series.
    try:
        revision, meta = _unified(code, (date.fromisoformat(end)+timedelta(days=1)).isoformat())
        if not revision or {start,end} & meta.get('suspended', set()):
            return None
        series, received = revision
        closes = {r['t']:r.get('c') for r in series if r['t'] in (start,end)}
        if not all(_finite(closes.get(d)) and closes[d] > 0 for d in (start,end)):
            return None
        return dict(start_close=closes[start], end_close=closes[end], fetched_at=received,
                    pct=round((closes[end]/closes[start]-1)*100, 4))
    except (OSError, ValueError, sqlite3.Error, TypeError, KeyError):
        return None


def follow_through(start, end, rows):
    result = []
    for r in rows:
        prices = _next_close(r['code'],start,end)
        key = 'missing'
        if prices:
            pct = prices['pct']
            if r['kind'] == 'bought':
                key = 'held'
            elif not r['closed'] or r['kind'] in ('unknown','pending','data_gap'):
                key = 'unverified'
            else:
                key = 'rose' if pct>0 else 'fell' if pct<0 else 'flat'
        result.append({**{k:r[k] for k in ('code','name','kind','signal_id','reason','industry')},
                       'classification':key,'prices':prices})
    result.sort(key=lambda x: ((x['prices'] or {}).get('pct', -1e9)), reverse=True)
    return dict(start=start,end=end,items=result,counts=dict(Counter(x['classification'] for x in result)),
                status='ready' if result and all(r['prices'] for r in result) else 'partial' if result else 'missing',
                adjustment='f',metric='close_to_next_close',post_hoc=True)


def market_summary(day):
    store = SnapshotStore()
    def panel(name):
        s = store.read(name,day)
        return s.body if s and s.body.get('day')==day else {}
    mood, capital, dragon = panel('mood-snapshot'), panel('capital-flow'), panel('lhb-daily')
    def pool_count(k, api):
        if not mood.get(k) and (mood.get('status')!='ready' or k not in mood or api in str(mood.get('gaps'))):
            return None
        return len(mood[k]) if isinstance(mood.get(k),list) else None
    tops = [{k:r.get(k) for k in ('name','code','window_days','net_inflow','change_pct','rank')}
            for r in capital.get('sectors',[]) if r.get('kind')=='industry' and _finite(r.get('net_inflow'))]
    leaders = [{k:r.get(k) for k in ('code','name','net_buy','net_amount')} for r in dragon.get('top_buy',[])[:3]]
    return dict(limit_up=pool_count('limit_up','stockpool_limit_up'),
                broken=pool_count('broken','stockpool_broken_board'),leaders=leaders,
                lhb_count=len(dragon['items']) if dragon.get('items') else None,
                sectors=sorted(tops, key=lambda r:-r['net_inflow'])[:4],
                at={k:v.get('updated_at') for k,v in [('mood',mood),('capital',capital),('dragon',dragon)]})


async def report(day):
    now = datetime.now(SH)
    calendar = sorted(set(await market_session.stored_calendar()))
    state = market_session.session_state(day, calendar)
    if not state['is_trade_day']:
        return dict(day=day,status=state['state'],reason=state['label'])
    after = state['next_trade_date']
    previous = max((d for d in calendar if d<day),default=None)
    today = now.date().isoformat()
    closed = today > day or (day == today and now.strftime('%H:%M')>=CLOSE)
    matured = after and (after<today or (after==today and now.strftime('%H:%M')>=CLOSE))
    decision, market, experiment = await asyncio.gather(
        decision_report(day), asyncio.to_thread(market_summary,day), holdout_comparison.comparison(day))
    future = (await candidate_basis.candidate_basis(after)) if after else None
    if matured:
        follow = await asyncio.to_thread(follow_through, day, after, decision['items'])
    elif previous and closed:
        prior = await decision_report(previous,details=False)
        follow = await asyncio.to_thread(follow_through, previous, day, prior['items'])
    else:
        follow = dict(status='pending',start=day,end=after,items=[],counts={})
    return dict(day=day,version='review-v1',generated_at=now.isoformat(),status='ready' if
                decision['items'] and future and future['status']=='ready' else 'partial',
                is_closed=closed, decisions=decision,market=market, next_session=future,
                follow=follow, holdout=experiment)


async def close_research(day):
    """Capture the evidence behind the three drill-downs at publication time.

    This is a retrospective snapshot. Its creation time never backdates the
    data, and an unavailable view must not prevent the core report being saved.
    """
    from app.services import experiment_lab, sector_evolution, trade_attribution, limit_diary

    async def load(name, fn, **kwargs):
        try:
            body = await asyncio.wait_for(fn(day, **kwargs), timeout=15)
            if body.get('day') != day:
                raise ValueError('unexpected day')
            # Do not let one non-serializable or non-finite value abort the archive.
            json.dumps(body, allow_nan=False)
            return name, body
        except Exception as exc:
            logging.getLogger(__name__).warning('close report %s %s: %s',day,name,type(exc).__name__)
            return name, dict(day=day, status='missing', reason='归档时未能核验该项')

    views = dict(await asyncio.gather(
        *(load(kind, sector_evolution.report, window=20, kind=kind)
          for kind in ('industry', 'concept', 'auction')),
        load('diary', limit_diary.workbench_report, window=20),
        load('attribution', trade_attribution.report),
        load('lab', experiment_lab.report)))
    return dict(day=day, captured_at=datetime.now(SH).isoformat(), views=views,
                incomplete=[k for k,v in views.items() if v.get('status') in ('missing','partial','invalid')])


async def archive(now, calendar):
    """Idempotent, derived close report only. No writes to ledgers or event history."""
    day = now.date().isoformat()
    if now.hour<15 or not market_session.session_state(day,calendar)['is_trade_day']:
        return
    data = await report(day)
    if not data.get('is_closed'):
        return
    data = {**data, 'research': await close_research(day)}
    path = Path(os.getenv('GUANMAI_REVIEW_ROOT',Path.home()/'.local/share/guanmai/warehouse/review'))/day
    path.mkdir(parents=True,exist_ok=True,mode=0o700)
    with NamedTemporaryFile('w', dir=path, encoding='utf-8',delete=False) as stream:
        try:
            json.dump(data,stream,ensure_ascii=False,allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name,path/f"close-{now.strftime('%H%M')}.json")
        finally:
            Path(stream.name).unlink(missing_ok=True)
