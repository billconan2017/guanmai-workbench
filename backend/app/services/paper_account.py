"""Prospective virtual cash account. No brokerage connectivity; no retroactive fills."""
import asyncio
import copy
import json
import logging
from datetime import date, datetime, timedelta
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from app.database import engine
from app.services import disclosure_guard
from app.services import paper_periods
from app.services.data_evidence import SH, quote_time
from app.liangmai.parsing import snapshot_records, number, source_date
from app.services.recent_replay import confirmation_gate
from app.services import dynamic_entry, session_marks, market_feed, intraday_discovery, minute_bars, order_ledger

RULES=dict(version='cash-hotspot-v1',initial_cash=100000,max_positions=4,max_weight=.20,max_exposure=.80,
           daily_entries=2,stop_loss=-.04,take_profit=.08,trailing_activate=.06,trailing_drawdown=.04,
           base_hold=2,max_hold=5,daily_loss_pause=.03,drawdown_pause=.10,
           commission=.0003,min_commission=5,transfer=.00001,sell_stamp=.0005,slippage=.001)
MANAGEMENT_VERSION = "staged-paper-v1"
_task=None

def initial(now):
    return dict(started_at=now.isoformat(),rules=RULES.copy(),cash=100000,positions=[],orders=[],gates={},peak_equity=100000,last_tick=None)

def market_open(now):
    hm=now.strftime('%H:%M')
    return '09:30'<=hm<'11:30' or '13:00'<=hm<'15:00'

def fresh(q, now, max_age=120):
    t=quote_time(q.get('t'))
    return bool(t and t.date()==now.date() and 0 <= (now-t).total_seconds() <= max_age and (number(q.get('p')) or 0)>0 and (number(q.get('v')) or 0)>0)


def fill_held_quotes(packets, held, ev, now, ambiguous=()):
    """Fill only missing/expired held marks from already received market packets.

    Keep the 120-second execution clock even for Youzi. Never replace a fresh
    direct quote, bind a different quote to an existing limit check, or use
    a prior mark as a price. A packet is selected as a whole, not field by field.
    """
    from app.liangmai.bar_units import snapshot_lots
    from app.services.exit_limits import _quote_ok

    if not market_open(now):
        return
    wanted = {code for code in held if code in packets and code not in ambiguous
              and not packets[code].get('limits') and not fresh(packets[code].get('quote', {}), now)}
    if not wanted:
        return
    choices = {}
    for api in ('market_snapshot_all', 'market_snapshot_youzi'):
        item = ev.get(api) or {}
        received = quote_time(item.get('fetched_at'))
        # A failed market refresh keeps the previous packet as "local" with
        # its original fetched_at. Both clocks must still pass independently.
        if item.get('status') not in ('ready', 'local') or not received or not (received.date() == now.date() and received <= now):
            continue
        by_code = {}
        for q in snapshot_records(item.get('payload')):
            code = q['code']
            if code in wanted:
                # Duplicate identities are not safe executable prices.
                by_code[code] = q if code not in by_code else None
        for code, q in by_code.items():
            if not q or not _quote_ok(q, code, now) or not fresh(q, now):
                continue
            stamp = quote_time(q['t'])
            prior = quote_time(held[code].get('mark_at'))
            if stamp > received or not market_open(stamp) or (prior and stamp < prior):
                continue
            if api == 'market_snapshot_youzi' and q.get('src') != 'youzi':
                continue
            amount = number(q.get('amt' if api == 'market_snapshot_youzi' else 'cje'))
            lots = snapshot_lots(number(q['p']), number(q['v']), amount)
            if not lots or lots <= 0:
                continue
            if code not in choices or stamp > choices[code][0]:
                choices[code] = (stamp, dict(q, t=stamp.isoformat(), quote_source=api,
                                             observed_at=received.isoformat(), raw_volume=q['v'],
                                             v=lots, volume_unit='lots', cje=amount))
    for code, (_, quote) in choices.items():
        packets[code]['quote'] = quote


def costs(gross, side, rules):
    return round(max(rules['min_commission'],gross*rules['commission'])+gross*(rules['transfer']+rules['slippage']+(rules['sell_stamp'] if side=='sell' else 0)),2)

def drawdown_breached(value, base, ratio):
    if not base or base <= 0:
        return False
    return round(value * 100) * 100 <= round(base * 100) * round((1 - ratio) * 100)


def sellable_shares(position, day):
    if day <= position['buy_day']:
        return 0
    locked = position.get('last_buy_shares', 0) if position.get('last_buy_day') == day else 0
    return max(0, position['shares'] - locked)


def quote_range_issue(quote, price):
    high, low = number(quote.get('h')), number(quote.get('l'))
    if high is None or low is None or not 0 < low <= high:
        return 'range_unavailable', '当日高低价待核验'
    if price is None or not low <= price <= high:
        return 'quote_range_conflict', '成交报价超出该笔行情的日内高低价'
    return None


def exit_blocker(quote, limits, mark, now):
    """Identify the first unmet execution check for a triggered sale."""
    if not fresh(quote, now):
        return 'quote_unavailable', '缺少两分钟内有效成交报价'
    lower, upper = number(limits.get('l')), number(limits.get('h'))
    if lower is None or upper is None:
        return 'limits_unavailable', '当日涨跌停价待核验'
    if mark < lower or mark > upper or upper <= lower:
        return 'price_conflict', '成交报价与涨跌停区间冲突'
    if mark == lower:
        return 'at_lower_limit', '报价在跌停价，未确认可卖'
    range_issue = quote_range_issue(quote, mark)
    if range_issue:
        return range_issue
    if number(quote['h']) == number(quote['l']):
        return 'single_price', '当日仅有单一成交价'
    return None


def settle_sale(state, position, shares, reason, quote, limits, now, partial_profit):
    # Average-cost basis is carried to cents; the final sale takes the rounding remainder.
    original_shares = position['shares']
    closing = shares == original_shares
    basis = position['cost'] if closing else round(position['cost'] * shares / original_shares, 2)
    gross = round(position['mark'] * shares, 2)
    fee = costs(gross, 'sell', state['rules'])
    pnl = round(gross - fee - basis, 2)
    state['cash'] = round(state['cash'] + gross - fee, 2)
    if closing:
        position.update(closed_at=now.isoformat(), exit_price=position['mark'], exit_reason=reason,
                        pnl=round(position.get('realized_partial', 0) + pnl, 2))
    else:
        position.update(shares=original_shares - shares, cost=round(position['cost'] - basis, 2),
                        realized_partial=round(position.get('realized_partial', 0) + pnl, 2))
        if partial_profit:
            position['trimmed_at'] = now.isoformat()
    action = 'close' if closing else 'reduce'
    state['orders'].append(dict(side='sell', action=action, code=position['code'], name=position['name'],
        at=now.isoformat(), quote_at=quote['t'], price=position['mark'], shares=shares, fees=fee,
        cash_after=state['cash'], reason=reason, pnl=pnl, position_id=position['id'],
        evidence=dict(quote=quote, limits=limits, cost_basis=basis, remaining_shares=original_shares-shares,
                      management=state['rules'].get('management'))))


# 柚子全市场快照的源时间（uptime）通常比拉取时刻晚 30–115 秒；120 秒窗口对它是常态性边缘拒绝，
# 量脉 502 时这份补样本就会白拉。柚子行用 180 秒窗口（源时间仍必须是当日、真实 uptime）。
YOUZI_FRESH_SECONDS = 180


def _gate_quotes(rows, now, quotes, source, prefer=False, max_age=120):
    """把一份全市场快照的有效报价并入 quotes。

    同代码保留源时间更新的一条；源时间相同（`prefer=True`，量脉主源）时覆盖先写入的补样本，
    这样量脉与柚子同一秒的报价仍以量脉为准。
    """
    stale_n = dropped_no_pc = 0
    for q in rows:
        change = number(q.get('pc'))
        if change is None or not fresh(q, now, max_age):
            stale_n += 1
            if change is None:
                dropped_no_pc += 1
            continue
        source_at = quote_time(q['t'])
        prior = quotes.get(q['code'])
        if prior is None or source_at > prior[0] or (prefer and source_at == prior[0]):
            quotes[q['code']] = (source_at, change, source)
    return stale_n, dropped_no_pc


def market_gate(ev, now):
    snapshot = ev.get('market_snapshot_all', {})
    rows = snapshot_records(snapshot.get('payload'))
    stamp = quote_time(snapshot.get('fetched_at'))
    updated_at = stamp.isoformat() if stamp else None
    status = snapshot.get('status', 'missing')
    # 量脉 market_snapshot_all 502/冷却时用柚子全市场实时快照补样本（独立证据
    # market_snapshot_youzi）：量脉仍是主源，同代码取源时间更新者，柚子命中数单列。
    youzi_snapshot = ev.get('market_snapshot_youzi') or {}
    youzi_rows = snapshot_records(youzi_snapshot.get('payload'))
    youzi_stamp = quote_time(youzi_snapshot.get('fetched_at'))
    diagnostics = dict(raw_n=len(rows), snapshot_status=status, snapshot_updated_at=updated_at,
                       snapshot_key=f"{now.date()}|{updated_at}|{len(rows)}" if stamp else None,
                       youzi_raw_n=len(youzi_rows),
                       youzi_updated_at=youzi_stamp.isoformat() if youzi_stamp else None)
    if not market_open(now):
        return dict(**diagnostics, allowed=False, reason='非连续交易时段，暂停新增买入',
                    sample=0, data_issue=False, active=False, breadth_pct=None, stale_n=None, dropped_no_pc=None,
                    youzi_sample=0)
    quotes = {}
    yz_stale, yz_no_pc = _gate_quotes(youzi_rows, now, quotes, 'youzi', max_age=YOUZI_FRESH_SECONDS)
    lm_stale, lm_no_pc = _gate_quotes(rows, now, quotes, 'liangmai', prefer=True)
    stale_n, dropped_no_pc = yz_stale + lm_stale, yz_no_pc + lm_no_pc
    sample = len(quotes)
    youzi_sample = sum(1 for _, _, src in quotes.values() if src == 'youzi')
    breadth = sum(change > 0 for _, change, _ in quotes.values()) / sample if sample else None
    diagnostics.update(sample=sample, stale_n=stale_n, dropped_no_pc=dropped_no_pc,
                       youzi_sample=youzi_sample, liangmai_sample=sample - youzi_sample,
                       breadth_pct=round(100 * breadth, 1) if breadth is not None else None)
    if sample < 1000:
        reason = '全市场快照获取失败，暂停新增买入' if status == 'error' else '全市场新鲜行情不足1000只'
        return dict(**diagnostics, allowed=False, reason=reason, data_issue=True, source_status=status)
    return dict(**diagnostics, allowed=breadth >= .35,
                reason='市场上涨占比不足35%' if breadth < .35 else '市场广度通过')

def advance(original, now, calendar, candidates, packets, market, *, disclosure=None):
    """Pure deterministic transition; the caller commits state and daily snapshot atomically."""
    state=copy.deepcopy(original);r=state['rules'];day=now.date().isoformat();hm=now.strftime('%H:%M')
    dynamic=r['version']==dynamic_entry.VERSION;cutoff='11:30' if dynamic else '10:00'
    management = r.get('management', {})
    management_start = quote_time(management.get('effective_at'))
    staged = dynamic and management.get('version') == MANAGEMENT_VERSION and management_start and now >= management_start
    positions=state['positions'];orders=state['orders'];decisions=[];trading=day in calendar and now.weekday()<5 and market_open(now)
    current=[p for p in positions if not p.get('closed_at')]
    if state.get('open_day')!=day:
        state.update(open_day=day,opening_equity=round(state['cash']+sum(p['shares']*p['mark'] for p in current),2))
    exit_intents = set()
    unverified_marks = set()
    hold_flags = state.setdefault('hold_flags', {})
    for p in current:
        available = sellable_shares(p, day)
        if trading and available == 0:
            key = f"{p['code']}:{day}"
            stamp = now.isoformat()
            note = hold_flags.setdefault(key, dict(code=p['code'], day=day, first_at=stamp, ticks=0))
            if note.get('last_at') != stamp:
                note.update(last_at=stamp, ticks=note['ticks'] + 1,
                            reason='T+1 锁定' if day <= p['buy_day'] else '无可卖股份')
        q=packets.get(p['code'],{}).get('quote',{})
        prior_date=source_date(p.get('mark_at'))
        if fresh(q,now) and prior_date and prior_date<day and str(p.get('mark_at',''))[11:16]>='15:00' and number(q.get('yc')) is not None and abs(number(q['yc'])-p['mark'])>.02:
            p['valuation_blocked']='前收盘价与上次收盘估值不一致，需核验除权及持股数量'
        if p.get('valuation_blocked'):
            decisions.append(dict(code=p['code'],name=p['name'],state='blocked',reason=p['valuation_blocked']));continue
        observed_mark = p['mark']
        if fresh(q,now):
            observed_mark = number(q['p'])
            if quote_range_issue(q, observed_mark):
                unverified_marks.add(p['code'])
            else:
                p.update(mark=observed_mark, mark_at=q['t'], high_water=max(p['high_water'], observed_mark))
        elif not trading and source_date(q.get('t'))==day and quote_time(q.get('t')) is not None and quote_time(q['t'])<=now and str(q.get('t'))[11:16]>='15:00' and (number(q.get('p')) or 0)>0:
            if quote_range_issue(q, number(q['p'])):
                unverified_marks.add(p['code'])
            else:
                p.update(mark=number(q['p']), mark_at=q['t'])
        if not trading or not available:continue
        hold=sum(p['buy_day']<d<=day for d in calendar);gain=observed_mark/p['price']-1
        reason=None
        sell_shares = available
        partial_profit = False
        if gain<=r['stop_loss']:reason='止损4%'
        elif staged and p['high_water']/p['price']-1>=r['trailing_activate'] and observed_mark/p['high_water']-1<=-r['trailing_drawdown']:
            reason='盈利回撤退出'
        elif gain>=r['take_profit'] and not (staged and p.get('trimmed_at')):
            reason='止盈8%'
            # At least one whole lot must remain. Hard exits retain priority.
            mature = hold >= r['max_hold'] and hm >= '14:50'
            if staged and not mature and available >= 200 and (number(q.get('pc')) or 0) >= 2:
                sell_shares = (available // 200) * 100
                partial_profit = True
                reason='达到8%止盈，强势延续先减仓'
        elif p['high_water']/p['price']-1>=r['trailing_activate'] and observed_mark/p['high_water']-1<=-r['trailing_drawdown']:reason='盈利回撤退出'
        elif hm>='14:50' and hold>=r['max_hold']:reason='持有5日到期'
        elif hm>='14:50' and hold>=r['base_hold'] and not (gain>=.02 and (number(q.get('pc')) or 0)>=2):reason='持有2日，强势延续条件未满足'
        if not reason:continue
        exit_intents.add(p['code'])
        lim=packets.get(p['code'],{}).get('limits',[]);stop=next((b for b in lim if source_date(b.get('t'))==day),{})
        blocked = exit_blocker(q, stop, observed_mark, now)
        if blocked:
            category, detail = blocked
            decisions.append(dict(code=p['code'],name=p['name'],state='blocked',
                reason=f'{reason}，{detail}，保留持仓', exit_trigger=reason, exit_blocker=category,
                exit_evidence=dict(checked_at=now.isoformat(),quote_at=q.get('t'),price=number(q.get('p')),
                    day_high=number(q.get('h')),day_low=number(q.get('l')),volume=number(q.get('v')),
                    prev_close=number(q.get('yc')),open=number(q.get('o')),change_pct=number(q.get('pc')),
                    mark=p['mark'],mark_at=p.get('mark_at'),shares=sell_shares,
                    lower=number(stop.get('l')),upper=number(stop.get('h')),limits_day=source_date(stop.get('t')),
                    limits_source=stop.get('source') or ('kline_stop_price_history' if stop else None))))
            continue
        settle_sale(state, p, sell_shares, reason, q, stop, now, partial_profit)
    current=[p for p in positions if not p.get('closed_at')]
    equity=round(state['cash']+sum(p['shares']*p['mark'] for p in current),2)
    state['peak_equity']=max(state['peak_equity'],equity)
    peak, opening = state['peak_equity'], state['opening_equity']
    if drawdown_breached(equity, peak, r['drawdown_pause']):
        pause_basis = 'peak'
    elif drawdown_breached(equity, opening, r['daily_loss_pause']):
        pause_basis = 'daily'
    else:
        pause_basis = 'none'
    pause = pause_basis != 'none'
    # With no triggered threshold show drawdown from peak; both comparisons use pre-buy equity.
    pause_base = opening if pause_basis == 'daily' else peak
    pause_ratio_actual = round(max(0, 1 - equity / pause_base), 8) if pause_base > 0 else None
    for s in candidates:
        key=str(s['id']);code=s['code'];packet=packets.get(code,{});q=packet.get('quote',{})
        entry_stage='signal'
        signal_trace={}
        def reject(reason,status='waiting'):
            decisions.append(dict(signal_id=s['id'],code=code,name=s['name'],state=status,reason=reason,entry_stage=entry_stage,**signal_trace))
        created=quote_time(s.get('created_at'))
        if not created or created.date().isoformat()!=day or created>now or (not dynamic and created.strftime('%H:%M')>='09:30'):
            reject('信号时间未通过核验');continue
        if day!=s['trade_date'] or created<quote_time(state['started_at']):
            reject('账户启动前信号不补记买入');continue
        if any(str(o.get('signal_id'))==key for o in orders if o['side']=='buy') or any(str(p['signal_id'])==key for p in positions):reject('已处理该信号','processed');continue
        # Entry-only veto, after exits and already processed signals. This pure
        # transition never reads current news on a historical replay.
        prior=state.get('entry_decisions',{}).get(key,{})
        if (hm>=cutoff and prior.get('at','')[:10]==day and prior.get('state')=='risk'
                and prior.get('signal_issue')=='disclosure_risk' and prior.get('disclosure')):
            # Do not recast an actual veto as missing data or a confirmed entry
            # at close. A notice first received after close has no effect here.
            decisions.append({**prior,'window_closed':True,'terminal_at':prior['at']})
            continue
        if disclosure is not None and hm<cutoff and not state.get('gates',{}).get(key,{}).get('terminal_at'):
            hit=disclosure_guard.block_for(disclosure,code,s.get('name'))
            if hit:
                entry_stage='disclosure'
                reject('公告风险：'+(hit.get('detail') or hit['reason']),'risk')
                decisions[-1].update(disclosure=hit,signal_issue='disclosure_risk')
                continue
        if dynamic:
            evidence=s.get('evidence',{})
            effective=quote_time(r.get('effective_at'))
            frozen=quote_time(evidence.get('source_frozen_at'))
            discovered=evidence.get('origin')==intraday_discovery.MODEL
            documented=(quote_time(evidence.get('observed_at'))==created and evidence.get('version')==intraday_discovery.MODEL
                        if discovered else frozen and frozen.date().isoformat()==evidence.get('previous_date') and evidence.get('previous_date','')<day)
            if s.get('strategy')!=dynamic_entry.STRATEGY or not effective or now<effective or not documented:
                reject('前晚名单或规则生效时间待核验');continue
            if hm>=cutoff:
                # A recorded terminal verdict is absorbed forever: replay it
                # verbatim even after the window closes, never re-derive.
                frozen_gate=state.get('gates',{}).get(key,{})
                if frozen_gate.get('terminal_at') and frozen_gate.get('state')=='expired':
                    reject(frozen_gate.get('reason','当日终态已记录'),'expired')
                    decisions[-1].update(window_closed=True,terminal_at=frozen_gate['terminal_at'],
                                         signal_issue=frozen_gate.get('issue'),
                                         missing_bars=frozen_gate.get('missing_bars',[]),
                                         signal_borrowed_bucket=frozen_gate.get('borrowed_bucket'))
                    continue
                # The scheduler may skip the 11:25 refresh entirely: 11:25 is
                # refresh/snapshot only and never terminalises a judgeable
                # candidate. At the 11:30 close the actual final verdict is
                # absorbed: unconfirmed candidates expire from the last
                # pre-close verdict; a candidate confirmed by its last
                # pre-close round stays confirmed (a missed buy is never
                # rewritten after the fact).
                if prior.get('at','')[:10]==day and prior.get('state') not in ('bought','processed'):
                    persisted=state.get('gates',{}).get(key,{})
                    if persisted.get('state')=='confirmed' and persisted.get('at','')[:10]==day:
                        # Confirmed before the close but never bought (e.g. the
                        # 11:29 round confirmed and no tick ran before 11:30):
                        # keep the actual confirmed terminal, do not flip it.
                        reject(persisted.get('reason','形态已确认，窗口结束未成交'),'confirmed')
                        decisions[-1].update(window_closed=True,terminal_at=persisted['at'],
                                             signal_issue=persisted.get('issue'),
                                             missing_bars=persisted.get('missing_bars',[]))
                        continue
                    reason=prior.get('reason','早盘入场窗口结束')
                    issue=prior.get('signal_issue') or 'not_strong'
                    state['gates'][key]={**state['gates'].get(key,{}),'state':'expired','issue':issue,
                                         'reason':reason,'at':now.isoformat(),'terminal_at':now.isoformat(),
                                         'missing_bars':prior.get('missing_bars',[])}
                    reject(reason,'expired')
                    decisions[-1].update(window_closed=True,terminal_at=now.isoformat(),
                                         signal_issue=issue,missing_bars=prior.get('missing_bars',[]))
                    continue
                reject(prior.get('reason','早盘入场窗口结束'),'expired')
                decisions[-1]['window_closed']=True
                if prior.get('terminal_at'):
                    decisions[-1].update(terminal_at=prior['terminal_at'],signal_issue=prior.get('signal_issue'),
                                         missing_bars=prior.get('missing_bars',[]))
                continue
            if not trading:reject('等待交易时段');continue
            # A terminal verdict (10:00 no-data expiry or the 11:30 window
            # close) is final for the day: a later round must never flip it
            # back to confirmed/waiting, even if a complete bucket arrives
            # afterwards. 11:25 only refreshes/snapshots judgeable candidates.
            # Check it BEFORE recomputing the gate so no fresh data can leak in.
            frozen=state.get('gates',{}).get(key,{})
            if frozen.get('terminal_at') and frozen.get('state')=='expired':
                reject(frozen.get('reason','当日终态已记录'),'expired')
                decisions[-1].update(signal_issue=frozen.get('issue'),terminal_at=frozen['terminal_at'],
                                     missing_bars=frozen.get('missing_bars',[]),
                                     signal_borrowed_bucket=frozen.get('borrowed_bucket'))
                continue
            gate=dynamic_entry.signal(packet.get('minutes',[]),now,evidence.get('opening_eligible',False),minutes1=packet.get('minutes1',[]),
                                      fallback_days=packet.get('fallback_days'))
            # Prior raw SQL rows are transient signal inputs (datetime/Decimal).
            # Keep the computed volume_evidence, not five days of rows in each
            # persisted gate, decision, order and audit. Leave the input intact.
            if 'fallback_days' in (gate.get('bar') or {}):
                gate['bar'] = {k:v for k,v in gate['bar'].items() if k!='fallback_days'}
            signal_trace.update(signal_bar=gate.get('bar'),signal_inputs=gate['inputs'],
                                signal_borrowed_bucket=gate.get('borrowed_bucket'),
                                minute_source=packet.get('minute_source','obs'),signal_state=gate['state'],
                                signal_level=gate['level'],bar_count=gate['bar_count'],pre_signal=gate['pre_signal'],
                                signal_inputs_asof=packet.get('minutes_observed_at'))
            observed=quote_time(packet.get('minutes_observed_at'))
            if not observed or observed>now or observed<created or observed.date()!=now.date():
                signal_trace.update(signal_level='none',pre_signal=None)
                reject('等待本轮分时核验');continue
            if hm>='10:00' and gate['level']=='none' and gate['issue']=='missing_bars' \
                    and not dynamic_entry.completed_bars(packet.get('minutes',[]),now) \
                    and key not in state.get('expired_missing',{}):
                # No judgeable complete bucket at all by 10:00: terminal for the
                # day. A real verdict on an older qualified bucket is not a gap.
                from app.services.minute_diagnostics import window_gaps
                gaps=gate.get('missing_bars') or window_gaps(packet.get('minutes',[]),now)
                detail=('缺 '+','.join(gaps)+' 采样分钟') if gaps else '无有效完整5分钟采样'
                reason=f"截至10:00仍无可判数据（{detail}），当日终止观察"
                state.setdefault('expired_missing',{})[key]=dict(reason=reason,issue='missing_bars',
                                                                 terminal_at=now.isoformat(),missing_bars=gaps)
                # The persisted gate must carry the same terminal verdict: a
                # stale 'waiting' entry would be copied again before noon close.
                state['gates'][key]={**gate,'state':'expired','issue':'missing_bars',
                                     'reason':reason,'at':now.isoformat(),
                                     'terminal_at':now.isoformat(),'missing_bars':gaps}
                reject(reason,'expired')
                decisions[-1].update(signal_issue='missing_bars',terminal_at=now.isoformat(),missing_bars=gaps)
                continue
            expired=state.get('expired_missing',{}).get(key)
            if expired:
                reject(expired['reason'],'expired')
                decisions[-1].update(signal_issue=expired['issue'],terminal_at=expired['terminal_at'],
                                     missing_bars=expired.get('missing_bars',[]))
                continue
            if discovered and gate['state']=='confirmed' and (gate.get('setup') not in ('breakout','reclaim') or quote_time(gate['bar']['t'])-timedelta(minutes=5)<created):
                reject('盘中新发现，等待入池后的完整确认K线');continue
            state['gates'][key]=gate
            if gate['state']!='confirmed':
                # 11:25 is refresh/snapshot only (owner ruling 2026-12-12):
                # candidates with judgeable data keep being evaluated under
                # the original rules until the 11:30 close. No pre-close
                # terminal freeze here; the window-closed branch absorbs the
                # real verdict at the first tick >= 11:30.
                reject(gate['reason'],gate['state'])
                decisions[-1].update(signal_issue=gate['issue'],missing_bars=gate.get('missing_bars',[]))
                continue
        else:
            # Preserve the actual bar-observation time if held-position checks finish later.
            # Without this timestamp, a packet arriving after 09:40 cannot recreate a gate.
            observed=quote_time(packet.get('minutes_observed_at')) or now
            if key not in state['gates'] and day in calendar and now.weekday()<5 and observed.date()==now.date() and observed<=now and '09:35'<=observed.strftime('%H:%M')<'09:40':
                g=confirmation_gate(day,packet.get('minutes',[]))
                if g['state']!='unknown':state['gates'][key]={**g,'at':observed.isoformat()}
            gate=state['gates'].get(key,{})
            if gate.get('state')=='rejected':reject(gate['reason'],'rejected');continue
            if hm>='10:00':
                prior=state.get('entry_decisions',{}).get(key,{})
                if prior.get('at','')[:10]==day:
                    reject(prior['reason'],prior['state']);decisions[-1]['window_closed']=True
                else:reject('入场窗口已结束，未记录买入','expired')
                continue
            if not trading:reject('等待开盘');continue
            if hm<'09:35':reject('等待首根5分钟线');continue
            gate=state['gates'].get(key,{})
            if gate.get('state')!='confirmed':reject(gate.get('reason') or ('首5分钟确认窗口已错过' if hm>='09:40' else '等待有效首5分钟线'),'rejected' if gate.get('state')=='rejected' else 'waiting');continue
            if hm<'09:40':reject('承接通过，等待09:40后的实时价格');continue
        entry_stage='account'
        if pause:reject('账户亏损阈值触发，暂停新增','risk');continue
        entry_stage='market'
        if not market.get('allowed'):reject(market['reason'],'risk');continue
        entry_stage='sector'
        if dynamic and not packet.get('sector',{}).get('allowed'):
            reject(packet.get('sector',{}).get('reason','板块数据待核验'),'risk');continue
        entry_stage='quote'
        if not fresh(q,now):reject('缺少两分钟内的同日行情');continue
        entry_stage='limits'
        validation=packet.get('entry_validation')
        if validation and validation['issue']:
            reject(validation['issue']);continue
        price=number(q['p']);bar=gate['bar'];ref=number(bar['c'])
        stops=validation['limits'] if validation else packet.get('limits',[])
        stop=next((b for b in stops if source_date(b.get('t'))==day),{})
        if stop.get('exit_only') or stop.get('execution_eligible') is False:
            reject('当前限价仅供持仓退出，等待买入限价核验');continue
        from app.services import entry_limits
        if stop.get('source')==entry_limits.SOURCE and not entry_limits.usable(stop,code,day,now,q):
            reject('盘口限价与当前报价不符，等待重新核验');continue
        lo,hi=number(stop.get('l')),number(stop.get('h'))
        if lo is None or hi is None:reject('当日涨跌停价待核验');continue
        if quote_range_issue(q, price):
            reject('当日高低价缺失或与报价不符，等待有效行情');continue
        if not lo<price<hi or number(q['h'])==number(q['l']):reject('涨跌停或单一价格，不假定成交');continue
        entry_stage='price'
        if not ref*.99<=price<=ref*1.01:reject('当前价偏离确认K线超过1%' if dynamic else '当前价偏离首5分钟收盘超过1%','filtered');continue
        if dynamic and (number(q.get('pc')) is None or not 0<number(q['pc'])<8):reject('实时涨幅须在0%至8%之间，继续观察','filtered');continue
        entry_stage='account'
        current=[p for p in positions if not p.get('closed_at')]
        held = next((p for p in current if p['code']==code), None)
        if any(o['code']==code and o['at'][:10]==day for o in orders):
            reject('同股当日不重复买入或回补','filtered');continue
        if current and r.get('allocation') == paper_periods.SINGLE:
            reject('单仓持有中，清仓前不增加买入','risk');continue
        if held:
            can_add = (staged and code not in exit_intents and sellable_shares(held,day)>0 and not held.get('added_at')
                       and not held.get('trimmed_at') and not held.get('valuation_blocked')
                       and price * held['shares'] > held['cost'] and price < held['price']*(1+r['take_profit'])
                       and sum(held['buy_day']<d<=day for d in calendar)<r['max_hold'])
            if not can_add:
                reject('持仓未满足再次确认补仓条件','filtered');continue
        if (not held and len(current)>=r['max_positions']) or sum(o['side']=='buy' and o['at'][:10]==day for o in orders)>=r['daily_entries']:
            reject('持仓或每日新增名额已满','risk');continue
        exposure=sum(p['mark']*p['shares'] for p in current)
        held_value = price * held['shares'] if held else 0
        weight_room = equity*r['max_weight'] - held_value
        if staged and (held or discovered):
            weight_room = min(weight_room, equity*management['tranche_weight'])
        budget=min(state['cash'],weight_room,max(0,equity*r['max_exposure']-exposure))
        budget=max(0,budget)
        if r.get('allocation') == paper_periods.SINGLE:
            shares=paper_periods.lot_size_for_budget(budget,price,code,r)
            if not shares:
                reject('单仓可用资金不足最低买入数量及费用','risk');continue
        else:
            shares=int(budget/price/100)*100
            while shares and shares*price+costs(shares*price,'buy',r)>budget:shares-=100
            if shares<=0:reject('可用资金不足一手及费用','risk');continue
        gross=round(price*shares,2);fee=costs(gross,'buy',r);cost=round(gross+fee,2)
        state['cash']=round(state['cash']-cost,2)
        if held:
            combined = held['shares'] + shares
            average = (held['price']*held['shares'] + gross) / combined
            held.update(shares=combined,price=average,cost=round(held['cost']+cost,2),
                        added_at=now.isoformat(),last_buy_day=day,last_buy_shares=shares)
            position_id=held['id']
        else:
            p=dict(id=key,signal_id=s['id'],code=code,name=s['name'],buy_day=day,bought_at=now.isoformat(),price=price,shares=shares,cost=cost,mark=price,mark_at=q['t'],high_water=price,rule=r['version'])
            positions.append(p)
            position_id=key
        reason=(('盘中新发现＋' if discovered else '前晚热点＋')+gate.get('setup_name','')+'＋实时市场与板块') if dynamic else '前晚热点＋竞价＋首5分钟承接＋实时市场广度'
        if held:
            reason='盈利持仓再次确认补仓＋'+reason
        orders.append(dict(side='buy',action='add' if held else 'open',code=code,name=s['name'],at=now.isoformat(),quote_at=q['t'],price=price,shares=shares,fees=fee,cash_after=state['cash'],reason=reason,position_id=position_id,signal_id=s['id'],evidence=dict(gate=gate,quote=q,limits=stop,market=market,sector=packet.get('sector'),rule_version=r['version'],management=management if staged else None,selection=s['evidence'].get('origin','prospective') if dynamic else 'auction')))
        reject('已按当前可核验报价模拟买入','bought')
    current=[p for p in positions if not p.get('closed_at')]
    equity=round(state['cash']+sum(p['mark']*p['shares'] for p in current),2)
    stale=[p['code'] for p in current if p['code'] in unverified_marks or source_date(p.get('mark_at'))!=day or (trading and not fresh(packets.get(p['code'],{}).get('quote',{}),now))]
    state['last_tick']=now.isoformat();state['gates']={k:v for k,v in state['gates'].items() if v['at'][:10]==day}
    state['expired_missing']={k:v for k,v in state.get('expired_missing',{}).items() if v.get('terminal_at','')[:10]==day}
    state['hold_flags'] = {key: note for key, note in hold_flags.items() if key.endswith(':' + day)}
    if hm<cutoff:
        state['entry_decisions']={str(d['signal_id']):{**d,'at':now.isoformat()} for d in decisions if 'signal_id' in d}
    active_ids={str(s['id']) for s in candidates}
    daily=dict(day=day,rule_version=r['version'],entry_until=cutoff,confirmed=sum(g.get('state')=='confirmed' and g['at'][:10]==day and (not dynamic or key in active_ids) for key,g in state['gates'].items()),equity=equity,cash=state['cash'],market_value=round(equity-state['cash'],2),return_pct=round((equity/r['initial_cash']-1)*100,3),daily_pnl=round(equity-state['opening_equity'],2),positions=len(current),buys=sum(o['side']=='buy' and o['at'][:10]==day for o in orders),sells=sum(o['side']=='sell' and o['at'][:10]==day for o in orders),decisions=decisions,market=market,stale_codes=stale,asof=now.isoformat(),status='估值待更新' if stale else '盘后记录' if hm>='15:00' else '盘中' if trading else '盘前等待',note='无符合条件的信号，保持现金' if not candidates and not current else '')
    daily['hold_notes'] = list(state['hold_flags'].values())
    daily.update(pause_basis=pause_basis, pause_ratio_actual=pause_ratio_actual)
    daily['realized_pnl'] = round(sum(o['pnl'] for o in orders if o['side']=='sell' and o['at'][:10]==day),2)
    daily['execution_revision']='evidence-repair-20261119'
    return state,daily

async def attach_fallback_volumes(connection, candidates, packets, day, now, calendar=None):
    """Load same-stock prior-five-session raw minute rows for buckets whose
    volume is missing, so the gate can use an identical, provably-known basis.
    Read-only; never rewrites history or manufactures samples."""
    from app.services.market_session import stored_calendar
    if calendar is None:
        calendar = await stored_calendar()
    prior = sorted(d for d in calendar if d < day)[-5:]
    if not prior:
        return
    needed = {}
    for s in candidates:
        packet = packets.get(s['code'])
        if not packet:
            continue
        bars = dynamic_entry.completed_bars(packet.get('minutes', []), now)
        # A complete price bucket with a missing volume also needs the prior
        # sessions: the fallback replaces only the volume, never the prices.
        if len(bars) >= 4 and any(number(b.get('v')) is None for b in bars[-4:]):
            needed[s['code']] = packet
    if not needed:
        return
    codes = list(needed)
    days = {}
    for d in prior:
        # asyncpg binds trade_date as a real date object (str fails toordinal).
        day_obj = date.fromisoformat(str(d))
        rows = (await connection.execute(text("""
            SELECT code, minute, open, high, low, price, volume, amount, source_at, observed_at, quality
            FROM v_minute_ok
            WHERE trade_date=CAST(:d AS date) AND code=ANY(CAST(:codes AS varchar[]))
            ORDER BY code, minute
        """), {'d': day_obj, 'codes': codes})).mappings().all()
        grouped = {}
        for row in rows:
            grouped.setdefault(row['code'], []).append(dict(row))
        if not grouped:
            # A moved session lives in the immutable archive; same as-of rules.
            grouped = await asyncio.to_thread(minute_bars._archived_rows, codes, day_obj,
                                              quote_time(str(d) + 'T15:05:00+08:00'))
        days[d] = grouped
    for code, packet in needed.items():
        fallback = {d: days[d].get(code, []) for d in prior}
        packet['fallback_days'] = fallback
        # Bind the prior-session rows onto the exact missing-volume bars too:
        # any caller judging those same bar dicts (with or without passing
        # fallback_days explicitly) then gets the identical, known basis.
        for bar in packet.get('minutes', []):
            if number(bar.get('v')) is None and bar.get('t'):
                bar['fallback_days'] = fallback


async def initialize(now=None):
    now=now or datetime.now(SH)
    async with engine.begin() as c:
        await c.execute(text('INSERT INTO wb_sim_account(id,state) VALUES(1,CAST(:s AS JSONB)) ON CONFLICT DO NOTHING'),{'s':json.dumps(initial(now))})

async def enable_dynamic(now=None):
    now=now or datetime.now(SH)
    async with engine.begin() as c:
        state=(await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1 FOR UPDATE'))).scalar()
        if not state or state['rules'].get('management',{}).get('version')==MANAGEMENT_VERSION:return
        state.setdefault('rule_history',[]).append(dict(rules=copy.deepcopy(state['rules']),ended_at=now.isoformat()))
        if state['rules']['version']!=dynamic_entry.VERSION:
            state['rules'].update(version=dynamic_entry.VERSION,effective_at=now.isoformat(),entry_until='11:30',setups=dynamic_entry.SETUPS)
        state['rules']['management']=dict(version=MANAGEMENT_VERSION,effective_at=now.isoformat(),tranche_weight=.10)
        await c.execute(text('UPDATE wb_sim_account SET state=CAST(:s AS JSONB),updated_at=now() WHERE id=1'),{'s':json.dumps(state)})

async def run(now=None):
    from app.services import workbench as wb
    from app.services import live_inputs
    from app.services.market_session import session_calendar, calendar_dates
    now=now or datetime.now(SH);day=now.date().isoformat()
    async with engine.connect() as guard:
        if not (await guard.execute(text('SELECT pg_try_advisory_lock(889910000)'))).scalar():return
        try:
            async with engine.connect() as c:
                original=(await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar()
                if not original:return
                # No replays and no duplicate minute runs after a restart.
                last=quote_time(original.get('last_tick'))
                if last and (now-last).total_seconds()<45:return
                candidates=[dict(s) for s in (await c.execute(text("SELECT id,code,name,trade_date,created_at,evidence FROM wb_paper_signals WHERE trade_date=:d AND strategy='close_auction_v2' ORDER BY (evidence->'row'->>'score')::numeric DESC,id"),{'d':day})).mappings()]
                pre=(await c.execute(text("SELECT payload FROM wb_paper_batches WHERE trade_date=:d AND phase='pre'"),{'d':day})).scalar()
            dynamic=original['rules']['version']==dynamic_entry.VERSION
            cutoff='11:30' if dynamic else '10:00'
            ev=await wb.evidence(day)
            calendar=await session_calendar(ev.get('basic_trade_calendar'),now)
            if not calendar:
                response=await wb.liangmai.call('basic_trade_calendar',{'year':day[:4]},ttl=3600)
                await wb.save_evidence('basic_trade_calendar',day,response)
                calendar=calendar_dates(response.get('data'),day) if response.get('ok') else []
            if day not in calendar:
                await write_failure(day,now,'非交易日' if calendar else '交易日历不可用');return
            if any(p['buy_day'][:4]!=day[:4] for p in original['positions'] if not p.get('closed_at')):
                from app.services.market_session import stored_calendar
                calendar=sorted(set(calendar+await stored_calendar()))
            if dynamic:
                async with engine.begin() as c:
                    await dynamic_entry.ensure_candidates(c,datetime.now(SH),calendar)
                    await intraday_discovery.register(c,ev,datetime.now(SH),dynamic_entry.STRATEGY)
                    candidates=[dict(s) for s in (await c.execute(text("SELECT id,code,name,strategy,trade_date,created_at,evidence FROM wb_paper_signals WHERE trade_date=:d AND strategy=:s ORDER BY (evidence->>'rank')::int,id"),{'d':day,'s':dynamic_entry.STRATEGY})).mappings()]
            codes=list(dict.fromkeys([p['code'] for p in original['positions'] if not p.get('closed_at')]+[s['code'] for s in candidates if now.strftime('%H:%M')<cutoff]))
            packets={code:{} for code in codes}
            held={p['code']: p for p in original['positions'] if not p.get('closed_at')}
            ambiguous_held = set()
            if codes:
                # Capture the expiring opening-bar gate before optional/bulk market calls.
                # The first five-minute window needs no quote or limit-price fetch.
                confirm_window='09:35'<=now.strftime('%H:%M')<'09:40'
                semaphore=asyncio.Semaphore(3)
                async def capture(code):
                    async with semaphore:
                        packets[code]['minutes']=await live_inputs.morning_minutes(code,day,datetime.now(SH)) if dynamic else await live_inputs.minutes(code,day,datetime.now(SH))
                        packets[code]['minutes_observed_at']=datetime.now(SH).isoformat()
                snapshot_mode=dynamic and minute_bars.configured_source()=='snapshot'
                start_capture='09:30' if snapshot_mode else '09:35'
                if confirm_window or (dynamic and start_capture<=now.strftime('%H:%M')<cutoff):
                    capture_codes=list(dict.fromkeys(s['code'] for s in candidates
                        if dynamic or str(s['id']) not in original['gates']))
                    if snapshot_mode:
                        at=datetime.now(SH)
                        try:
                            one,snapshot=await minute_bars.minute_sets(capture_codes,day,at)
                            local=await minute_bars.execution_bars5_many(capture_codes,day,at,snapshot=snapshot)
                        except (SQLAlchemyError, TimeoutError) as exc:
                            logging.getLogger(__name__).error('Local minute read failed: %s',type(exc).__name__)
                            local={code:[] for code in capture_codes}
                            one={}
                        for code,rows in local.items():
                            packets[code].update(minutes=rows,minutes1=one.get(code,[]),minutes_observed_at=at.isoformat(),minute_source='snapshot')
                    else:
                        await asyncio.gather(*(capture(code) for code in capture_codes))
                if dynamic:
                    ev=await wb.evidence(day)
                    for candidate in candidates:
                        if candidate['code'] in packets:packets[candidate['code']]['sector']=dynamic_entry.sector_gate(ev,candidate['evidence']['row'].get('industry'),datetime.now(SH))
                    # The candidate transaction has already released its connection.
                    # Finish these reads before waiting for quotes or locking cash.
                    async with engine.connect() as history:
                        await attach_fallback_volumes(history,candidates,packets,day,now,calendar)
                quote_codes=[code for code in codes if code in held or ('09:35' if dynamic else '09:40')<=now.strftime('%H:%M')<cutoff]
                if quote_codes:
                    response=await wb.liangmai.call('market_quote_multi',{'stock_codes':','.join(quote_codes)},ttl=10)
                    seen_held = set()
                    for q in snapshot_records(response.get('data')):
                        if q['code'] in held:
                            if q['code'] in seen_held:
                                packets[q['code']].pop('quote', None)
                                ambiguous_held.add(q['code'])
                                continue
                            seen_held.add(q['code'])
                        if q['code'] in packets:packets[q['code']]['quote']=q
                    ev['market_snapshot_all']=await market_feed.latest(day)
                    fill_held_quotes(packets, held, ev, datetime.now(SH), ambiguous_held)
                    current_market=market_gate(ev,datetime.now(SH))
                    async def limit_for(code):
                        async with semaphore:
                            packet=packets[code]
                            eligible=not dynamic or code in held or (current_market.get('allowed') and packet.get('sector',{}).get('allowed') and dynamic_entry.signal(packet.get('minutes',[]),datetime.now(SH),next((s['evidence'].get('opening_eligible') for s in candidates if s['code']==code),False))['state']=='confirmed')
                            if eligible and market_open(now) and fresh(packet.get('quote',{}),datetime.now(SH)):
                                if code in held:
                                    # A fallback snapshot must not corroborate its own price limits.
                                    proof = ev
                                    if packet['quote'].get('quote_source') == 'market_snapshot_all':
                                        proof = dict(ev, market_snapshot_all={})
                                    ctx = (proof, held[code], original['orders'], calendar) if sellable_shares(held[code], day) else None
                                    packet['limits']=await live_inputs.limits(
                                        code,day,datetime.now(SH),packet['quote'],held_fallback=True,exit_context=ctx)
                                else:
                                    packet['limits']=await live_inputs.limits(code,day,datetime.now(SH),packet['quote'])
                    await asyncio.gather(*(limit_for(code) for code in quote_codes))
            # Use actual completion time: a slow request cannot backdate a gate or fill.
            async with engine.begin() as c:
                locked=(await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1 FOR UPDATE'))).scalar()
                snapshot=(await c.execute(text("SELECT status,payload,fetched_at FROM wb_evidence WHERE trade_date=:d AND api='market_snapshot_all'"),{'d':day})).mappings().first()
                ev['market_snapshot_all']=dict(snapshot) if snapshot else {}
                youzi_snapshot=(await c.execute(text("SELECT status,payload,fetched_at FROM wb_evidence WHERE trade_date=:d AND api='market_snapshot_youzi'"),{'d':day})).mappings().first()
                if youzi_snapshot: ev['market_snapshot_youzi']=dict(youzi_snapshot)
                observed=datetime.now(SH)
                # A newer packet can arrive while waiting for the limit calls.
                fill_held_quotes(packets, held, ev, observed, ambiguous_held)
                # Must check AFTER all network awaits and acquiring the current account lock.
                # The small private file is atomic, local and read once per batch.
                disclosure=disclosure_guard.screening(day,observed)
                from app.services import entry_preflight
                entry_preflight.recheck(packets,candidates,day,observed,disclosure,ev)
                state,daily=advance(locked,observed,calendar,candidates,packets,market_gate(ev,observed),disclosure=disclosure)
                daily['disclosure']=disclosure_guard.exclusions(disclosure,candidates)
                if not candidates:
                    daily['note']='等待有效前晚观察池' if dynamic else '等待09:26竞价筛选' if observed.strftime('%H:%M')<'09:26' else '今日主策略未选出竞价候选' if pre else '竞价名单尚未冻结，不能据此认定没有合格标的'
                await c.execute(text('UPDATE wb_sim_account SET state=CAST(:s AS JSONB),updated_at=now() WHERE id=1'),{'s':json.dumps(state)})
                # Same transaction: every real fill in the JSON state gains exactly one
                # ledger row (deterministic order_id, ON CONFLICT DO NOTHING). A crash
                # before commit rolls back both; a retry converges to the same rows.
                await order_ledger.sync_fills(c,state)
                await c.execute(text("INSERT INTO wb_sim_days(day,payload) VALUES(:d,CAST(:s AS JSONB)) ON CONFLICT(day) DO UPDATE SET payload=jsonb_strip_nulls(jsonb_build_object('valuation_checks',wb_sim_days.payload->'valuation_checks')) || excluded.payload,updated_at=now()"),{'d':day,'s':json.dumps(daily)})
                await c.execute(text('INSERT INTO wb_sim_audit(day,payload) VALUES(:d,CAST(:s AS JSONB))'),{'d':day,'s':json.dumps(daily)})
        finally:await guard.execute(text('SELECT pg_advisory_unlock(889910000)'))

async def write_failure(day,now,reason):
    async with engine.begin() as c:
        await c.execute(text("INSERT INTO wb_sim_days(day,payload) VALUES(:d,CAST(:s AS JSONB)) ON CONFLICT(day) DO UPDATE SET payload=wb_sim_days.payload || excluded.payload,updated_at=now()"),{'d':day,'s':json.dumps(dict(day=day,status=reason,error=reason,asof=now.isoformat()))})

async def safe_run(now):
    try:await run(now)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).error('Virtual account tick failed: %s',type(exc).__name__)
        # Do not persist exception text: upstream requests can carry credentials.
        await write_failure(now.date().isoformat(),now,'模拟执行异常，未补造成交；请检查服务日志')

_completed_mark = None
_mark_retry_at = 0

async def check_session_marks(now, slot):
    global _completed_mark, _mark_retry_at
    try:
        if await session_marks.reconcile(now,slot):
            _completed_mark = (now.date(),slot)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).error('Session mark reconciliation failed: %s', type(exc).__name__)
    finally:
        _mark_retry_at = datetime.now(SH).timestamp()+60

def trigger(now):
    global _task
    hm=now.strftime('%H:%M')
    if now.date()!=datetime.now(SH).date():return
    slot=session_marks.session_end(now)
    if slot:
        if _completed_mark!=(now.date(),slot) and now.timestamp()>=_mark_retry_at and (_task is None or _task.done()):
            _task=asyncio.create_task(check_session_marks(now,slot))
        return
    if now.weekday()<5 and ('09:00'<=hm<='11:30' or '13:00'<=hm<='15:10' or hm in ('15:45','17:30')) and (_task is None or _task.done()):
        _task=asyncio.create_task(safe_run(now))

AUDIT_DETAIL_LIMIT = 360


async def report(day=None, *, compact=False, active=False):
    quality_day = day or datetime.now(SH).date().isoformat()
    async with engine.connect() as c:
        state=(await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar()
        if active and state and quality_day < state.get('period_from', ''):
            quality_day = datetime.now(SH).date().isoformat()
        state, start, end = paper_periods.for_day(state, quality_day)
        bounds = dict(start=start, end=end)
        if compact:
            days = (await c.execute(text('SELECT payload FROM wb_sim_days WHERE day=:day'),
                                    {'day': quality_day})).scalars().all()
            # The dashboard needs counts from the selected session, never the full
            # evidence trees from every minute of the last fourteen sessions.
            audit_checks = (await c.execute(text("""
                SELECT w.day,a.asof,a.market,a.entry_until,a.buys,a.pause_basis,
                    coalesce((
                        SELECT jsonb_agg(to_jsonb(d)) FROM jsonb_to_recordset(a.decisions)
                            d(signal_id text, code text, name text, state text, reason text,
                              entry_stage text, window_closed boolean, signal_issue text, terminal_at text)
                         WHERE d.signal_id IS NOT NULL
                    ), '[]'::jsonb) AS decisions
                  FROM wb_sim_audit w
                  CROSS JOIN LATERAL jsonb_to_record(w.payload)
                      a(asof text, market jsonb, entry_until text, buys int, pause_basis jsonb, decisions jsonb)
                 WHERE w.day=:day ORDER BY w.id DESC
            """), {'day': quality_day})).mappings().all()
            recent = reversed(audit_checks)
            audit = []
        else:
            days=(await c.execute(text('SELECT payload FROM wb_sim_days WHERE day>=:start AND day<:end ORDER BY day DESC LIMIT 500'),bounds)).scalars().all()
            # One snapshot covers all checks and keeps full decision details only for the latest rounds.
            audit_checks=(await c.execute(text("""
                SELECT CASE WHEN row_number() OVER (ORDER BY id DESC) <= :detail_limit THEN payload
                            ELSE jsonb_build_object('asof',payload->'asof','market',payload->'market')
                       END AS entry
                  FROM wb_sim_audit WHERE day=:day ORDER BY id DESC
            """),{'day':quality_day,'detail_limit':AUDIT_DETAIL_LIMIT})).scalars().all()
            audit=audit_checks[:AUDIT_DETAIL_LIMIT]
            recent=(await c.execute(text("SELECT payload FROM wb_sim_audit WHERE day IN (SELECT day FROM wb_sim_days WHERE day>=:start AND day<:end ORDER BY day DESC LIMIT 14) AND substring(payload->>'asof',12,5)>='09:35' AND substring(payload->>'asof',12,5)<coalesce(payload->>'entry_until','10:00') ORDER BY id"),bounds)).scalars().all()
    if not state:return {'ready':False}
    current=[p for p in state['positions'] if not p.get('closed_at')];closed=[p for p in state['positions'] if p.get('closed_at')]
    equity=round(state['cash']+sum(p['shares']*p['mark'] for p in current),2)
    for position in current:
        position['sellable_shares'] = sellable_shares(position, datetime.now(SH).date().isoformat())
    from app.services.execution_audit import summarize,session_quality
    ledger_check=order_ledger.selfcheck(state)
    from app.services import decision_outcome
    now = datetime.now(SH)
    for row in days:
        if row.get('day') != quality_day or row.get('rule_version') != dynamic_entry.VERSION:
            continue
        for decision in row.get('decisions', []):
            if decision.get('signal_id') is None:
                continue
            decision['decision_outcome'] = decision_outcome.derive(
                quality_day, decision['signal_id'], now=now, orders=state.get('orders'),
                gates=state.get('gates'), day_decision=decision,
                audit_decisions=audit_checks, summary_at=row.get('asof'))
    if compact:
        audit = [{key: row.get(key) for key in ('day', 'asof', 'pause_basis')}
                 for row in audit_checks if row.get('pause_basis')][:1]
    return dict(ready=True,quality_day=quality_day,ledger_selfcheck=ledger_check,market_quality=session_quality(audit_checks),execution_health=summarize(recent),started_at=state['started_at'],last_tick=state['last_tick'],rules=state['rules'],rule_history=state.get('rule_history',[]),cash=state['cash'],equity=equity,market_value=round(equity-state['cash'],2),return_pct=round((equity/state['rules']['initial_cash']-1)*100,3),realized_pnl=round(sum(p['pnl'] for p in closed)+sum(p.get('realized_partial',0) for p in current),2),closed=len(closed),win_rate=round(sum(p['pnl']>0 for p in closed)/len(closed)*100,1) if closed else None,positions=current,orders=list(reversed(state['orders'])),gates=state['gates'],days=list(days),audit=list(audit),period_from=state.get('period_from') or (state.get('started_at') or '')[:10],prior_period=bool(state.get('prior_account')),note=f"模拟本金 {state['rules']['initial_cash']:,.0f} 元。仅模拟成交，单边滑点 0.1%。未核验的行情不交易，不补造历史成交。"+(f"本期自 {state['period_from']} 起，之前的账户期不并入当前权益。" if state.get('period_from') else '') )
