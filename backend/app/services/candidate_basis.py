"""Read-only provenance for an auction sampling list and the previous close's strategy pool."""
from datetime import date, datetime, timedelta

from sqlalchemy import text

from app.database import engine
from app.services import auction_poll, market_session, research
from app.services.data_evidence import SH, quote_time

GROUPS = {'hot': '热点跟踪', 'obs': '观察优先', 'pick': '候选补位'}
SOURCES = ('stockpool_limit_up', 'stockpool_strong', 'lhb_daily')
SIGNALS = {'hot_auction_v1': '热点竞价', 'close_auction_v2': '盘后竞价',
           'close_auction_v1': '盘后竞价', 'morning_dynamic_v2': '早盘跟踪'}


def _now():
    return datetime.now(SH)


async def _read(target, previous, cutoff, now):
    """No current wb_evidence, outcome, fill, account or network lookups."""
    async with engine.connect() as c:
        batch = (await c.execute(text("""
            SELECT created_at, payload FROM wb_paper_batches
            WHERE phase='review' AND trade_date=:d AND created_at<=:cutoff
        """), dict(d=previous, cutoff=cutoff))).mappings().first()
        if not batch:
            return None, [], [], None
        frozen = batch['created_at']
        signals = (await c.execute(text("""
            SELECT code, name, strategy, created_at FROM wb_paper_signals
            WHERE trade_date=:d AND created_at<=:frozen ORDER BY id
        """), dict(d=previous, frozen=frozen))).mappings().all()
        # Match the exact historic receipts referenced by the frozen batch. A
        # later evening refresh may include lists unavailable at freeze time.
        times = [t for s in batch['payload'].get('sources', [])
                 if s.get('api') in SOURCES and (t := quote_time(s.get('fetched_at'))) and t <= frozen]
        receipts = (await c.execute(text("""
            SELECT api, status, fetched_at, payload FROM wb_evidence_history
            WHERE trade_date=:d AND api=ANY(:apis) AND fetched_at=ANY(:times)
            ORDER BY id
        """), dict(d=previous, apis=list(SOURCES), times=times))).mappings().all() if times else []
        poll = (await c.execute(text("""
            SELECT groups, codes, provenance, started_at FROM wb_auction_poll_days
            WHERE trade_date=:d AND started_at<=:now
        """), dict(d=target, now=now))).mappings().first() if target <= now.date().isoformat() else None
    return batch, signals, receipts, poll


def _close_evidence(payload, receipts, frozen, gaps):
    """Reapply only the official evidence labels, never rerank the frozen membership."""
    history = {(r['api'], quote_time(r['fetched_at'])): r for r in receipts}
    ev, sources = {}, []
    for source in payload.get('sources', []):
        api = source.get('api')
        at = quote_time(source.get('fetched_at'))
        if not at or at > frozen or at.date() != frozen.date():
            gaps.append(f"{source.get('name') or api}收件时间未核实")
            continue
        sources.append(dict(api=api, name=source.get('name'), rows=source.get('rows'),
                            status=source.get('status'), fetched_at=at.isoformat()))
        if api not in SOURCES or source.get('status') == 'empty':
            continue
        record = history.get((api, at))
        if record and source.get('status') == record['status'] and record['status'] in ('ready', 'local'):
            ev[api] = record
        else:
            gaps.append(f"{source.get('name') or api}缺原始回执")
    return sources, {r['code']: r for r in research.preparation_rows(ev)}


def _item(code, group, rank, *, previous, frozen, strategy, observation, hot, evidence, signals, decisions):
    selected = strategy.get(code)
    signal = signals.get(code)
    from_signal = group == 'pick' and not selected
    row = (selected or observation.get(code)) if not from_signal else None
    row = row or (evidence.get(code) if code in hot and not from_signal else None) or {}
    tags = row.get('reasons') or []
    decision = decisions.get(code) or {}
    if from_signal:
        if not signal:
            return None
        origin, at = 'prior_signal', quote_time(signal['created_at'])
        reason = '前日信号 · ' + SIGNALS.get(signal['strategy'], '历史跟踪')
    elif selected or (group == 'obs' and code in observation):
        origin, at = 'review', frozen
        reason = ' + '.join(tags) or '前晚观察池入选'
    elif code in hot:
        origin, at = 'hot', frozen
        reason = ' + '.join(tags) or f'热点排序第 {hot[code]} 位'
    else:
        return None
    name = row.get('name') or decision.get('name') or (signal or {}).get('name') or code
    return dict(code=code, name=name, group=group, group_label=GROUPS.get(group, '盘后观察'),
                rank=rank, origin=origin, source_day=previous, source_at=at.isoformat(),
                strategy_selected=bool(selected), strategy_rank=selected.get('rank') if selected else None,
                hot_rank=hot.get(code), reason=reason, reasons=tags, industry=row.get('industry'),
                industry_count=row.get('industry_count'), amount=row.get('amount'), price=row.get('price'),
                overlap=row.get('overlap'), net_amount=row.get('net_amount'),
                strategy_reason=decision.get('reason'), signal_strategy=signal['strategy'] if from_signal else None)


async def candidate_basis(target_day: str) -> dict:
    """Project prior-close evidence; sampled, strategy-selected and bought are distinct."""
    target = date.fromisoformat(target_day)
    now = _now()
    calendar = await market_session.stored_calendar()
    state = market_session.session_state(target_day, calendar)['state']
    previous = market_session.session_state((target - timedelta(days=1)).isoformat(), calendar)['display_date']
    opening = quote_time(f'{target_day}T{auction_poll.WINDOW_START}')
    cutoff = min(opening, now)
    result = dict(target_day=target_day, source_day=previous, source_at=None, phase=None,
                  status='missing', as_of=cutoff.isoformat(), groups={k: [] for k in GROUPS},
                  total=0, items=[], strategy_count=0, strategy_items=[], sources=[], gaps=[])
    if state == 'closed':
        return dict(result, status='closed', reason='目标日休市，无竞价')
    if state != 'open' or not previous:
        return dict(result, status='calendar_unknown', reason='交易日历未确认')
    batch, signals, receipts, poll = await _read(target_day, previous, cutoff, now)
    frozen = quote_time(batch['created_at']) if batch else None
    if not frozen or frozen > cutoff or frozen.date().isoformat() != previous:
        return dict(result, reason=f'{previous} 尚无可核验的盘后冻结名单')
    payload = batch['payload']
    window = payload.get('window') or {}
    if window.get('buy_date', target_day) != target_day or window.get('signal_date', previous) != previous:
        return dict(result, reason='盘后记录与交易日历不一致')
    if poll:
        started = quote_time(poll['started_at'])
        if (not started or not opening <= started <= now or started.date() != target
                or poll['provenance'].get('previous_date') != previous):
            return dict(result, reason='已采名单的来源日或启动时刻未核实')
        phase, groups = 'recorded', poll['groups']
        result['poll_started_at'] = started.isoformat()
    else:
        # Reuse the production allocator. Its fallback to the last extant batch
        # is disallowed here when the true previous exchange session is absent.
        _, groups, provenance = await auction_poll.frozen_universe(target_day)
        if provenance.get('previous_date') != previous:
            return dict(result, reason='前一交易日名单未核实')
        phase = 'preview' if now < opening else 'reconstructed'
    gaps = result['gaps']
    sources, evidence = _close_evidence(payload, receipts, frozen, gaps)
    obs = payload.get('observation') or {}
    selected = {r['code']: dict(r, rank=i) for i, r in enumerate(payload.get('rows', []), 1)}
    prior = {}
    for signal in signals:
        stamp = quote_time(signal.get('created_at'))
        if stamp and stamp.date() == frozen.date() and stamp <= frozen:
            prior.setdefault(signal['code'], signal)
    context = dict(previous=previous, frozen=frozen, strategy=selected, signals=prior,
                   hot={code: i for i, code in enumerate(payload.get('hot_codes', []), 1)},
                   observation={r['code']: r for r in obs.get('rows', [])},
                   decisions={r['code']: r for r in obs.get('decisions', [])}, evidence=evidence)
    by_code = {}
    for group, size in auction_poll.GROUP_SIZES:
        for code in groups.get(group, [])[:size]:
            item = _item(code, group, len(result['groups'][group])+1, **context)
            if item and code not in by_code:
                result['groups'][group].append(code)
                by_code[code] = item
        count = len(result['groups'][group])
        if count < size:
            gaps.append(f'{GROUPS[group]}已核实 {count}/{size}')
    if poll and set(poll['codes']) != set(by_code):
        gaps.append('已采代码与核实名单不一致')
    strategy_items = [by_code.get(code) or _item(code, 'strategy', row['rank'], **context)
                      for code, row in selected.items()]
    status = ('partial' if gaps else 'ready') if by_code else 'missing'
    notes = {'preview': '尚未开市 · 竞价观察预排', 'recorded': '竞价采集名单',
             'reconstructed': '无竞价实收名单 · 按当时记录重建'}
    return dict(result, status=status, phase=phase, source_at=frozen.isoformat(), sources=sources,
                total=len(by_code), items=list(by_code.values()), strategy_items=strategy_items,
                strategy_count=len(selected), hot_count=len(context['hot']),
                reason=notes[phase] if by_code else '无可核验的竞价名单')
