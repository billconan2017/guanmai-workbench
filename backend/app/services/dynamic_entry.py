"""Prospective morning setups. Completed bars only; a failed setup is not terminal."""
from app.services import disclosure_guard
from datetime import timedelta
from app.liangmai.parsing import number
from app.services.data_evidence import quote_time
from app.services.market_mood import pool

VERSION = 'cash-morning-v2'
STRATEGY = 'morning_dynamic_v2'
SETUPS = {'opening': '开盘延续', 'reclaim': '回踩转强', 'breakout': '平台突破'}


def completed_bars(rows, now):
    out = {}
    for b in rows:
        stamp = quote_time(b.get('t'))
        values = {k: number(b.get(k)) for k in ('o', 'h', 'l', 'c', 'v')}
        if not stamp or stamp.date() != now.date() or stamp > now or not '09:35' <= stamp.strftime('%H:%M') <= '11:30':
            continue
        # A missing volume does not erase an otherwise complete price bucket:
        # keep the bar (v stays None) so the same-stock prior-session fallback
        # can supply an identical, provably-known basis. Invalid prices or a
        # non-positive known volume still disqualify the bar.
        prices = [values[k] for k in ('o', 'h', 'l', 'c')]
        if stamp.minute % 5 or stamp.second or any(v is None or v <= 0 for v in prices):
            continue
        if values['v'] is not None and values['v'] <= 0:
            continue
        if b.get('execution_local'):
            arrived=quote_time(b.get('observed_at'))
            if not arrived or arrived>now:
                continue
        if b.get('quality','ok') != 'ok' or number(b.get('sf', 0)) != 0 or not values['l'] <= min(values['o'], values['c']) <= max(values['o'], values['c']) <= values['h']:
            continue
        out[stamp] = {**b, **values}
    return [out[t] for t in sorted(out)]


def input_evidence(rows,now):
    end=now.replace(minute=now.minute//5*5,second=0,microsecond=0)
    by_end={quote_time(b.get('t')):b for b in rows}
    out=[]
    for i in reversed(range(4)):
        t=end-timedelta(minutes=5*i)
        if not '09:35'<=t.strftime('%H:%M')<='11:30':
            continue
        row=by_end.get(t,{})
        item={k:row[k] for k in ('source_at','observed_at','native_observed_at','native_volume_source',
                                  'snapshot_quality','snapshot_missing_minutes','snapshot_volume_missing','volume_basis','calibrated_minutes',
                                  'native_evidence_id','native_lots_verified','quality','data_bucket') if k in row}
        item.update(t=t.strftime('%Y-%m-%d %H:%M:%S'),source=row.get('source','obs' if row else 'missing'),
                    usable=bool(completed_bars([row],now)))
        out.append(item)
    return out


def fallback_volume(bar, now, fallback_days=None):
    """Same stock, same bucket, previous five sessions; identical volume basis,
    provably known before the decision instant. Missing days stay listed.
    fallback_days may also be supplied explicitly by the caller (the packet
    loader attaches it per code); a bar-level dict keeps working."""
    from app.services.minute_bars import aggregate
    stamp = quote_time(bar.get('t'))
    basis = bar.get('volume_basis','sampled_counter')
    days = bar.get('fallback_days') or fallback_days or {}
    values, sources, missing = [], [], []
    for d in sorted(days, reverse=True)[:5]:
        rows = days[d] or []
        # Knowability, not a fabricated close+slack cutoff: a prior session's
        # bar is business-complete by its own session end, and usable here iff
        # its receipt time is <= this decision instant (a 15:37 receipt judged
        # next morning is legitimately known). Latest known revision per minute
        # wins; source_at must stay inside the bar's own minute (same stock,
        # same bucket, same basis is enforced below).
        session_end = quote_time(f'{d}T15:00:00+08:00')
        usable = []
        for r in rows:
            observed = quote_time(r.get('observed_at'))
            source = quote_time(r.get('source_at'))
            if observed is None or observed > now or source is None or source > now:
                continue
            usable.append(r)
        # Latest known revision per minute wins (aggregate keeps the last row
        # per minute, so feed receipts in arrival order).
        usable.sort(key=lambda r: quote_time(r.get('observed_at')))
        same = next((b for b in aggregate(usable, d, max(now, session_end))
                     if b['t'][11:] == stamp.strftime('%H:%M:%S')
                     and b.get('quality')=='ok' and b.get('volume_basis')==basis
                     and number(b.get('v')) is not None and b['v']>0), None)
        if same is None:
            missing.append(d)
        else:
            values.append(float(same['v']))
            sources.append(dict(day=d, v=float(same['v']), basis=basis,
                                source_at=same['source_at'], observed_at=same['observed_at']))
    return dict(values=values, sources=sources, missing_days=missing,
                basis=basis, bucket=stamp.strftime('%H:%M') if stamp else None)


def note_evaluated(evidence, bars, purpose):
    # Audit metadata only. Missing minute-level proof stays unknown on native 5m bars.
    indexed = {item['t']:item for item in evidence}
    for bar in bars:
        stamp = bar['t']
        item = indexed.get(stamp)
        if item is None:
            item = dict(t=stamp,source=bar.get('source','obs'),source_at=bar.get('source_at'),
                        observed_at=bar.get('observed_at'),usable=True)
            evidence.append(item)
            indexed[stamp] = item
        item.setdefault('evaluated_for',[]).append(purpose)
        item.setdefault('data_bucket',bar.get('data_bucket',{'complete':None,'points':[]}))


def comparable_volumes(recent):
    # The old observation source compares its untouched same-source values.
    basis=[b.get('volume_basis','native_lots' if b.get('native_lots_verified') and
                 b.get('source') not in ('wb_market_minute','sampled_calibrated_1m') else 'source') for b in recent]
    qualified=any(b.get('execution_local') and b.get('source') not in ('wb_market_minute','obs') for b in recent)
    if not qualified or set(basis)=={'sampled_counter'}:
        values=[number(b.get('v')) for b in recent]
        # Never return a list with None holes: the caller must see 'unavailable'
        # and route the missing bucket through the prior-session fallback.
        return values if all(v is not None and v>0 for v in values) else None
    native=[number(b['v'] if b.get('source')=='calibrated_1m' and scale=='native_lots' else b.get('native_volume'))
            for b,scale in zip(recent,basis)]
    return native if all(v is not None and v>0 for v in native) else None


def window_volumes(recent, now, fallback_days=None):
    """Four-bar comparison volumes with a same-stock five-session fallback.

    A missing bucket volume may be replaced only by the same bucket on a
    previous session with the identical basis, known before the decision.
    Returns (volumes|None, evidence). Never mixes bases across buckets.
    fallback_days: {day: [raw minute rows]} for this same stock, attached by
    the production loader; each bar may also carry its own fallback_days.
    """
    def basis_of(b):
        if b.get('volume_basis'):
            return b['volume_basis']
        # A merged native candle keeps its verified native-lots basis.
        if b.get('native_lots_verified') and b.get('source') not in ('wb_market_minute','sampled_calibrated_1m'):
            return 'native_lots'
        return 'source'
    bases = {basis_of(b) for b in recent}
    volumes = comparable_volumes(recent)
    if volumes is not None:
        return volumes, dict(method='same_day', values=volumes)
    if len(bases) != 1:
        # 口径混用时不比较（量纲不可假设：sampled_counter 每行单位不同）。
        # 把四桶的 basis 与校准分钟数留在证据里，便于判断是数据缺口还是口径冲突。
        counts: dict[str, int] = {}
        for r in recent:
            counts[basis_of(r)] = counts.get(basis_of(r), 0) + 1
        majority = max(sorted(counts), key=lambda k: counts[k])
        buckets = [dict(t=b['t'], basis=basis_of(b), v=number(b.get('v')),
                        calibrated_minutes=b.get('calibrated_minutes'),
                        source=b.get('source')) for b in recent]
        off = [b for b in recent if basis_of(b) != majority]
        # 唯一偏离桶且其量本身缺失（校准分钟不足，不是真量纲冲突）：尝试按多数口径
        # 用同股前五交易日同刻量回补这一桶，补到则四桶同口径可比；补不到仍整体降级，
        # 绝不跨口径比较。
        single_missing = len(off) == 1 and number(off[0].get('v')) is None
        if single_missing:
            off_bar = off[0]
            fb = fallback_volume({**off_bar, 'volume_basis': majority}, now, fallback_days)
            if fb['values']:
                recovered = fb['values'][0]
                src = fb['sources'][0]
                vals, prov = [], []
                for b in recent:
                    if basis_of(b) != majority:
                        vals.append(recovered)
                        prov.append(dict(t=b['t'], origin='prior_sessions_mean', v=recovered,
                                         basis=majority, day=src.get('day'),
                                         source_at=src.get('source_at'), observed_at=src.get('observed_at')))
                    else:
                        rv = number(b.get('v'))
                        vals.append(rv)
                        prov.append(dict(t=b['t'], origin='same_day', v=rv, basis=majority))
                if all(v is not None and v > 0 for v in vals):
                    return vals, dict(method='recovered', values=vals, basis=majority,
                                      recovered_bucket=dict(t=off_bar['t'], origin='prior_sessions_mean',
                                                            basis=majority, day=src.get('day'),
                                                            calibrated_minutes=off_bar.get('calibrated_minutes')),
                                      provenance=prov)
        reason = ('四桶口径混用且唯一偏离桶缺量，历史同口径回补不足' if single_missing
                  else '四桶成交量口径不同')
        return None, dict(method='unavailable', reason=reason,
                          bases=sorted(bases), majority=majority, buckets=buckets,
                          off_basis=[dict(t=b['t'], basis=basis_of(b),
                                          calibrated_minutes=b.get('calibrated_minutes'))
                                     for b in recent if basis_of(b) != majority])
    basis = bases.pop()
    values, provenance, missing = [], [], []
    for b in recent:
        v = number(b.get('v'))
        if v is not None and v > 0:
            values.append(v)
            provenance.append(dict(t=b['t'], origin='same_day', v=v, basis=basis))
            continue
        fb = fallback_volume({**b, 'volume_basis': basis}, now, fallback_days)
        if fb['values']:
            mean = sum(fb['values'])/len(fb['values'])
            values.append(mean)
            provenance.append(dict(t=b['t'], origin='prior_sessions_mean', v=mean,
                                   basis=basis, sources=fb['sources'], missing_days=fb['missing_days']))
        else:
            missing.append(dict(t=b['t'], missing_days=fb['missing_days'], basis=basis))
    if missing:
        return None, dict(method='unavailable', reason='缺少同口径且当时可知的历史同刻量',
                          missing=missing, provenance=provenance)
    return values, dict(method='prior_sessions_fallback', values=values, provenance=provenance)


def _confirmed_signal(rows, now, opening_eligible=False, *, fallback_days=None):
    bars = completed_bars(rows, now)
    result = dict(state='waiting', issue='not_strong', reason='等待早盘转强形态', version=VERSION, at=now.isoformat(),
                  inputs=input_evidence(rows,now))
    if not '09:35' <= now.strftime('%H:%M') < '11:30':
        return {**result, 'state': 'expired', 'issue':'window', 'reason': '早盘入场窗口结束' if now.strftime('%H:%M') >= '11:30' else '等待首根完整5分钟线'}
    # A newer bucket that is missing or incomplete does not veto an earlier
    # qualified bucket: evaluate the most recent qualified bucket with the
    # original rules and record the borrow instant. Fresh-quote / risk checks
    # downstream stay independent of this borrow.
    boundary = now.replace(minute=now.minute//5*5,second=0,microsecond=0)
    # Bucket label T is the exclusive right edge of [T-5, T): the five covered
    # sample minutes are the start labels T-5..T-1 (same as aggregate()).
    def bucket_minutes(end_label):
        return [(end_label-timedelta(minutes=n)).strftime('%H:%M') for n in range(5,0,-1)]
    local = [b for b in rows if (b.get('source') in ('wb_market_minute','calibrated_1m','sampled_calibrated_1m') or b.get('execution_local'))
             and (stamp:=quote_time(b.get('t'))) and stamp.date()==now.date() and stamp<=now]
    latest = max(local, key=lambda b:b['t'], default=None)
    if not bars:
        if latest and latest.get('execution_local') and quote_time(latest['t'])<boundary:
            bt=boundary
            missing=bucket_minutes(bt)
            return {**result,'issue':'missing_bars','missing_bars':missing,
                    'reason':f"当前完成的5分钟桶缺失：{boundary.strftime('%H:%M')}桶无本地采样记录"}
        if latest:
            missing=list(latest.get('missing_minutes') or [])
            if not missing:
                missing=bucket_minutes(quote_time(latest['t']))
            detail=('缺 '+','.join(missing)) if missing else '无有效不同采样分钟'
            return {**result,'issue':'missing_bars','bar':latest,'missing_bars':missing,
                    'reason':f"{latest['t'][11:16]}桶不完整（{detail}），有效采样分钟须≥4/5"}
        # No local rows at all: still name the five expected sample minutes of
        # the current boundary bucket so downstream verdicts stay structured.
        missing=bucket_minutes(boundary)
        return {**result, 'issue':'missing_bars', 'missing_bars':missing,
                'reason':'等待新鲜的完整5分钟线（'+boundary.strftime('%H:%M')+'桶无采样：缺 '+','.join(missing)+'）'}
    last = bars[-1]
    if latest and latest['t'] > last['t']:
        # Record which incomplete/absent newer bucket was skipped and when the
        # older qualified bucket was borrowed, with its real timestamp kept.
        missing=list(latest.get('missing_minutes') or [])
        if not missing:
            missing=bucket_minutes(quote_time(latest['t']))
        result['borrowed_bucket']=dict(used_bar=last['t'],evaluated_at=now.isoformat(),
                                       latest_bucket=latest['t'],latest_complete=False,
                                       missing_minutes=missing)
    elif latest and latest.get('execution_local') and quote_time(latest['t'])<boundary \
            and quote_time(last['t'])<boundary:
        # Both the newest local bucket and the qualified bucket are older than
        # the current boundary: the current boundary bucket has no local sample.
        # Name its five expected start-labelled minutes instead of an empty list.
        result['borrowed_bucket']=dict(used_bar=last['t'],evaluated_at=now.isoformat(),
                                       latest_bucket=None,boundary_bucket=boundary.strftime('%Y-%m-%d %H:%M:%S'),
                                       latest_complete=False,missing_minutes=bucket_minutes(boundary))
    result['bar'] = last
    note_evaluated(result['inputs'], [last], 'last_completed')
    if last['c'] <= last['o']:
        return {**result, 'reason':f"{last['t'][11:16]}桶未转强（收{last['c']}≤开{last['o']}），继续观察"}
    if last['c']/last['o']-1 > .03:
        return {**result, 'issue':'too_fast', 'reason':'当前5分钟拉升超过3%，继续观察'}
    setup = None
    # Auction confirmation is useful for the opening only, not a whole-morning veto.
    if opening_eligible and now.strftime('%H:%M') < '09:45' and bars[0]['t'][11:16] == '09:35' and bars[0]['c'] > bars[0]['o'] and last['c'] >= bars[0]['c']:
        note_evaluated(result['inputs'], [bars[0]], 'opening')
        setup = 'opening'
    if len(bars) >= 4:
        recent = bars[-4:]
        note_evaluated(result['inputs'], recent, 'four_bar_window')
        contiguous = all(quote_time(b['t'])-quote_time(a['t']) == timedelta(minutes=5) for a,b in zip(recent,recent[1:]))
        prior = recent[:-1]; peak = max(b['h'] for b in prior)
        volumes, volume_evidence = window_volumes(recent, now, fallback_days)
        result['volume_evidence'] = volume_evidence
        if contiguous and last['c'] > prior[-1]['h'] and last['c'] >= sum(b['c'] for b in recent[-3:])/3:
            reclaim=prior[-1]['c'] < prior[-2]['c'] and prior[-1]['l'] >= peak*.96
            breakout=last['c'] > peak and last['c'] <= peak*1.015
            if volumes is None and (reclaim or breakout) and not setup:
                return {**result,'issue':'verification','reason':'形态价格已达，四桶成交量口径待核验：'+volume_evidence.get('reason','缺量')}
            if volumes is not None:
                base_vol=sum(volumes[:-1])/3
                if reclaim and volumes[-1]>=base_vol:
                    setup='reclaim'
                elif breakout and volumes[-1]>=base_vol*1.3:
                    setup='breakout'
                if reclaim or breakout:
                    basis={b.get('volume_basis') for b in recent}
                    result['volume_basis']=('native_1m' if basis=={'native_lots'} else 'source' if basis=={'sampled_counter'}
                                            else 'native_5m' if any(b.get('native_evidence_id') for b in recent) else 'source')
                    result['volume_values']=volumes
    if setup:
        result.update(state='confirmed', issue='confirmed', reason=SETUPS[setup]+'，待实时价格与环境核验', setup=setup, setup_name=SETUPS[setup], reference=last['c'])
        if result.get('borrowed_bucket'):
            # Name the borrowed bucket in the reason itself, not only in the
            # structured field: no newer complete bucket existed at this tick.
            result['reason'] += '（无新完整桶，借用'+last['t'][11:16]+'桶评估）'
    else:
        end = quote_time(last['t'])
        start = max(end - timedelta(minutes=15), end.replace(hour=9,minute=35))
        available = {quote_time(b['t']) for b in bars}
        expected = [end - timedelta(minutes=5*i) for i in range(4)]
        gaps = [t.strftime('%H:%M') for t in reversed(expected) if t >= start and t not in available]
        if gaps:
            result.update(issue='missing_bars', reason='转强形态缺少完整5分钟线：缺 '+','.join(gaps)+' 桶', missing_bars=gaps)
        elif local:
            result['reason'] = f"{last['t'][11:16]}桶已完整但形态未达（{result['reason']}）"
    return result


def pre_signal(rows,now):
    """Three consecutive bullish 1m candles; compare the last with three earlier volumes."""
    from app.services.minute_bars import SESSIONS
    minute=now.replace(second=0,microsecond=0)
    session=next(((start,end) for start,end in SESSIONS if start < minute.time() <= end),None)
    by_end={}
    for b in rows:
        t,seen=quote_time(b.get('t')),quote_time(b.get('observed_at'))
        source=quote_time(b.get('source_at'))
        if not (session and t and t.date()==now.date() and session[0]<t.time()<=session[1]
                and t.second==0 and t.microsecond==0 and t<=now and seen and source
                and source<=min(t,seen) and seen<=now and b.get('quality') in ('ok','calibrated')):
            continue
        prices=[number(b.get(k)) for k in ('o','h','l','c')]
        if None in prices or not 0<prices[2]<=min(prices[0],prices[3])<=max(prices[0],prices[3])<=prices[1]:
            continue
        if t not in by_end or quote_time(by_end[t]['observed_at'])<=seen:
            by_end[t]=b
    last=max(by_end,default=None)
    ends=[last-timedelta(minutes=i) for i in (3,2,1,0)] if last else []
    recent=[by_end[t] for t in ends if t in by_end]
    expires_at=None
    if last:
        session_end=last.replace(hour=session[1].hour,minute=session[1].minute)
        expires_at=min(last+timedelta(seconds=90),session_end+timedelta(minutes=1,microseconds=-1))
    summary=dict(matched=False,bar_count=len(recent),last_ends=[b['t'] for b in recent],
                 inputs=[{key:b.get(key) for key in ('t','source_at','observed_at','source','quality')} for b in recent],
                 expires_at=expires_at.isoformat() if expires_at else None,
                 returns_pct=[round((b['c']/b['o']-1)*100,5) for b in recent[-3:]],
                 volumes=[b.get('v') for b in recent],volume_ratio=None,
                 sources=[b['source'] for b in recent],volume_basis=None)
    if expires_at and now>expires_at:
        return {**summary,'reason':'最近已完成分钟超过90秒'}
    if len(recent)!=4:
        return {**summary,'reason':'前3根均量与末根需4个连续已完成分钟'}
    scales={b['volume_basis'] for b in recent}
    if len(scales)!=1 or not scales<={'native_lots','sampled_counter'}:
        return {**summary,'reason':'四根分钟成交量口径不同'}
    summary['volume_basis']=scales.pop()
    if any(number(b.get('v')) is None or b['v']<0 or 'v' in b.get('counter_resets',[]) for b in recent):
        return {**summary,'reason':'缺少可靠的分钟成交量或累计量已回退'}
    mean=sum(b['v'] for b in recent[:3])/3
    if mean<=0:
        return {**summary,'reason':'前三根成交量均值为零'}
    ratio=recent[-1]['v']/mean
    summary['volume_ratio']=round(ratio,5)
    matched=all(b['c']>b['o'] for b in recent[-3:]) and recent[-1]['v']>mean
    return {**summary,'matched':matched,'reason':'分钟三连阳且末根量超前三均量' if matched else '分钟阳线或量比未达条件'}


def signal(rows,now,opening_eligible=False,*,minutes1=(),fallback_days=None):
    gate=_confirmed_signal(rows,now,opening_eligible,fallback_days=fallback_days)
    pre=pre_signal(minutes1,now)
    confirmed=gate['state']=='confirmed'
    level='confirmed' if confirmed else 'pre' if pre['matched'] else 'none'
    if level=='pre':
        gate={**gate,'state':'pre','reason':pre['reason']+'，等待5分钟确认','confirmed_issue':gate['issue'],'confirmed_reason':gate['reason']}
    return {**gate,'level':level,'bar_count':len(completed_bars(rows,now)) if confirmed else pre['bar_count'],
            'pre_signal':pre}


def sector_gate(ev, industry, now):
    """Use only same-day, recently observed pools; unknown is not weak or zero."""
    for key in ('stockpool_limit_up', 'stockpool_broken_board'):
        item=ev.get(key, {});stamp=quote_time(item.get('fetched_at'))
        if not stamp or stamp.date()!=now.date() or not 0 <= (now-stamp).total_seconds() <= 600 or pool(ev,key) is None:
            return dict(allowed=False, reason='板块与封板数据待更新', data_issue=True)
    up=pool(ev,'stockpool_limit_up');broken=pool(ev,'stockpool_broken_board')
    seal=len(up)/len(set(up)|set(broken))
    count=sum(str(r.get('hy') or r.get('hybk') or '未归类')==industry for r in up.values()) if industry and industry!='未归类' else 0
    return dict(allowed=count>=1 and seal>=.5, reason='板块与封板通过' if count>=1 and seal>=.5 else '所属板块未共振或封板率低于50%，继续观察', sector_count=count, seal_rate=round(seal*100,1), at=now.isoformat())


async def ensure_candidates(connection, now, calendar):
    """Register the frozen previous-session pool at the actual current time."""
    import json
    from sqlalchemy import text
    day=now.date().isoformat()
    if day not in calendar or not '09:26' <= now.strftime('%H:%M') < '11:30':return
    previous=max((d for d in calendar if d<day), default=None)
    batch=(await connection.execute(text("SELECT payload,created_at FROM wb_paper_batches WHERE phase='review' AND trade_date=:d"),{'d':previous})).mappings().first()
    if not batch or batch['created_at'].astimezone(now.tzinfo).date().isoformat()!=previous or batch['created_at']>=now:return
    auctions=(await connection.execute(text("SELECT code,evidence FROM wb_paper_signals WHERE trade_date=:d AND strategy='close_auction_v2'"),{'d':day})).mappings().all()
    eligible={r['code']:r['evidence']['row'] for r in auctions}
    # Not all morning registrations were auction winners. Screen the original
    # frozen pool again, including names absent from today's auction feed.
    warnings=disclosure_guard.screening(day,now)
    for rank,row in enumerate(batch['payload'].get('rows',[])[:30]):
        code=row['code']
        if disclosure_guard.block_for(warnings,code,row.get('name')):continue
        evidence=dict(row={**row,'auction_pct':eligible.get(code,{}).get('auction_pct')},rank=rank,previous_date=previous,source_frozen_at=batch['created_at'].isoformat(),opening_eligible=code in eligible,origin='prospective',version=VERSION)
        await connection.execute(text('INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence,created_at) VALUES(:d,:s,:c,:n,CAST(:e AS JSONB),:at) ON CONFLICT DO NOTHING'),dict(d=day,s=STRATEGY,c=code,n=row['name'],e=json.dumps(evidence,ensure_ascii=False),at=now))
