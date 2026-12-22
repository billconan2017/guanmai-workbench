"""Read-only, same-clock auction and flow controls. No gateway calls or order writes.

Only dated receipts available at each sample time count. A missing UI panel is
not a changed signal. The 09:15 research sample is not a strategy universe.
"""
from datetime import datetime
import json
from pathlib import Path
import os

from app.chart_feed.panel_windows import row_time
from app.liangmai.parsing import number, records
from app.services import auction_evidence, context_strategy, fuyao_panels
from app.services.data_evidence import quote_time, SH
from app.services.recent_replay import choose_candidates
from app.services.selection_funnel import VERSION, LIMITS, STRATEGY

CLOSE_APIS = {'stockpool_limit_up', 'stockpool_strong', 'stockpool_broken_board', 'lhb_daily'}


def _at(value, day, now):
    stamp = quote_time(value)
    if stamp and stamp.date().isoformat() == day and stamp <= now:
        return stamp


def _valid(code):
    return isinstance(code, str) and len(code) == 6 and code.isascii() and code.isdigit()


def candidate_codes(cur, day: str, now: datetime | None = None) -> list[str]:
    cur.execute("""SELECT codes FROM wb_auction_poll_days
        WHERE trade_date=%s AND started_at <= %s AND started_at >= %s""",
                (day, now or datetime.now(SH), day + 'T09:15:00+08:00'))
    row = cur.fetchone()
    return list(dict.fromkeys(c for c in (row[0] or []) if _valid(c))) if row else []


def _poll(cur, day, now, codes):
    cur.execute("""SELECT round, received_at, per_code, rate_error, timeout
        FROM wb_auction_poll_rounds WHERE trade_date=%s AND received_at<=%s
        AND started_at>=%s AND started_at<%s AND started_at<=received_at ORDER BY round""",
                (day, now, day+'T09:15:00+08:00', day+'T09:25:00+08:00'))
    rounds = []
    for seq, seen, metrics, limited, timeout in cur.fetchall():
        usable = []
        for c in codes:
            info = (metrics or {}).get(c) or {}
            at = _at(info.get('quote_at'), day, seen)
            if (at and at.strftime('%H:%M') >= '09:15' and (seen-at).total_seconds() <= 30
                    and info.get('price_valid')):
                usable.append(c)
        rounds.append(dict(seq=seq, at=seen.astimezone(SH).isoformat(), fresh_priced=len(usable),
                           limited=bool(limited), timeout=bool(timeout)))
    return dict(source='liangmai.market_quote_multi', frozen_codes=codes,
                rounds=len(rounds), full_rounds=sum(r['fresh_priced']==len(codes)==50 for r in rounds),
                rate_or_timeout_rounds=sum(r['limited'] or r['timeout'] for r in rounds),
                last=rounds[-1] if rounds else None)


def _receipt(cur, day, api, cutoff):
    cur.execute("""SELECT fetched_at,payload FROM wb_evidence_history
        WHERE trade_date=%s AND api=%s AND fetched_at BETWEEN %s AND %s AND status='ready'
        ORDER BY fetched_at DESC,id DESC LIMIT 1""", (day,api,day+'T00:00:00+08:00',cutoff))
    row = cur.fetchone()
    return (row[0].astimezone(SH),row[1]) if row else (None, None)


def _selection(cur, day, now):
    empty = dict(baseline=None, without_youzi=None, equal=None)
    cur.execute("""SELECT created_at,payload FROM wb_paper_batches
        WHERE trade_date=%s AND phase='pre' AND created_at<=%s""", (day,now))
    pre = cur.fetchone()
    if not pre:
        return dict(empty,status='not_frozen')
    frozen = _at(pre[0],day,now)
    if not frozen or not '09:26' <= frozen.strftime('%H:%M') < '09:30':
        return dict(empty,status='invalid_freeze')
    previous = pre[1].get('previous_date')
    signals = pre[1].get('signals',[])
    cur.execute("""SELECT created_at,payload FROM wb_paper_batches
        WHERE trade_date=%s AND phase='review' AND created_at<%s""",(previous, frozen))
    prior = cur.fetchone()
    if not prior or not previous or previous >= day or not _at(prior[0],previous,frozen):
        return dict(empty,status='missing_previous_review')
    prior_at, payload = prior
    sources = payload.get('sources') or []
    if ({s.get('api') for s in sources} != CLOSE_APIS
            or any(not _at(s.get('fetched_at'),previous,prior_at) for s in sources)):
        return dict(empty,status='unverified_close_sources')
    primary = STRATEGY if payload.get('rule')==VERSION else 'close_auction_v1'
    actual = {key:[s['row']['code'] for s in signals if s.get('strategy')==key]
              for key in ('hot_auction_v1',primary)}
    out = dict(empty,baseline=actual,previous=previous,frozen_at=frozen.isoformat())
    received, merged = _receipt(cur,day,'auction_morning_grab_amount',frozen)
    if (not received or received.strftime('%H:%M') < '09:26'
            or any(quote_time(s.get('auction_fetched_at'))!=received for s in signals)):
        return dict(out,status='unverified_freeze_clock')
    cur.execute("""SELECT DISTINCT ON(api) api,status,payload FROM wb_evidence_history
        WHERE trade_date=%s AND api=ANY(%s) AND fetched_at BETWEEN %s AND %s
        ORDER BY api,fetched_at DESC,id DESC""",
        (day,['auction_rank:'+k for k in auction_evidence.RANKINGS],day+'T09:26:00+08:00',received))
    inputs = {api.split(':')[1]:dict(ok=status=='ready',data=rows)
              for api,status,rows in cur.fetchall()}
    # Recompute from the four named Liangmai receipts, not a later merged
    # snapshot. If the archived production batch cannot be reproduced, abstain.
    if any(r.get('source') not in (None,'liangmai') or r.get('src') not in (None,'liangmai')
           or (quote_time(r.get('time')) or received)>received
           for packet in inputs.values() if packet['ok'] for r in records(packet['data'])):
        return dict(out,status='unverified_rank_sources')
    result = auction_evidence.merge_rankings(inputs,day)
    rows = result['data']
    if not rows or rows != records(merged):
        return dict(out,status='rank_receipt_mismatch')
    groups = {'hot_auction_v1':set(payload['hot_codes']),
              primary:{r['code'] for r in payload['rows']}}
    picks = {key:[r['code'] for r in choose_candidates(rows,day,pool,
                  limit=LIMITS['auction'] if key==STRATEGY else 3)] for key,pool in groups.items()}
    context=payload.get('context_strategy') or {}
    if context.get('version')==context_strategy.VERSION and context.get('ready'):
        allowed={'market_snapshot_all','stockpool_limit_up','stockpool_broken_board',
                 'stockpool_limit_down','anomaly_emotion_cycle'}
        provenance=context.get('sources') or []
        if (context.get('day')!=previous or not provenance
                or any(s.get('api') not in allowed or not _at(s.get('fetched_at'),previous,prior_at)
                       for s in provenance)):
            out['context_status']='unverified_close_sources'
        else:
            key=context_strategy.STRATEGY
            actual[key]=[s['row']['code'] for s in signals if s['strategy']==key]
            picks[key]=[r['code'] for r in context_strategy.auction_candidates(context,rows,day)]
    cur.execute("""SELECT code,created_at FROM wb_paper_signals WHERE trade_date=%s
        AND strategy='morning_dynamic_v2' AND created_at<=%s
        AND evidence->>'origin'='prospective'
        AND evidence->>'opening_eligible'='false'""", (day,now))
    early = [c for c,created in cur.fetchall() if c in picks.get(STRATEGY,[]) and created < frozen]
    return dict(out,status='compared',without_youzi=picks,equal=picks==actual,ranked=len(rows),
                ranking_rows=result['_meta']['coverage'],receipt_at=received.isoformat(),
                dynamic_frozen_before_selection=sorted(early))


def _ths(day, now, kind, codes):
    panel = fuyao_panels.read(kind, day)
    seen = _at(panel.get('received_at'),day,now)
    at = _at(panel.get('provider_at'),day,min(now,seen) if seen else now)
    if (panel.get('day')!=day or panel.get('source')!='fuyao' or not seen or not at
            or at.strftime('%H:%M')<'09:25'):
        return None
    if kind=='auction':
        phase,state=panel.get('auction_phase'),panel.get('data_status')
        final=(phase=='final' and state=='ready') or (
            state=='final' and phase and phase not in ('live','pre','pending'))
        if (not final or panel.get('day_basis')!='session_final' or panel.get('pool')!='auction_poll'
                or (seen-at).total_seconds()>120):
            return None
    rows = [r for r in panel['items'] if _valid(r.get('code'))]
    if kind=='benchmark':
        return dict(count=len(rows),received_at=seen.isoformat())
    return dict(count=len(rows),sample_prices={r['code']:float(r['auction_price']) for r in rows
                if r['code'] in codes and (number(r.get('auction_price')) or 0)>0},
                at=at.isoformat(),received_at=seen.isoformat())


def _auction(cur,day,now,codes):
    seen,body = _receipt(cur,day,'youzi_auction_snapshot',now)
    yz = {}
    if seen and isinstance(body, dict):
        for r in body.get('rows',[]):
            at = _at(r.get('uptime'),day,seen)
            if (at and '09:25'<=at.strftime('%H:%M')<'09:30' and _valid(r.get('code'))
                    and (number(r.get('price')) or 0)>0):
                yz[r['code']]=float(r['price'])
    ths = _ths(day,now,'auction',codes)
    prices = ths['sample_prices'] if ths else {}
    common = yz.keys() & prices.keys()
    return dict(poll=_poll(cur,day,now,codes),selection=_selection(cur,day,now),
        youzi_universe=dict(count=len(yz),sample_matches=len(set(codes)&yz.keys()),received_at=seen.isoformat()) if seen else None,
        fuyao_candidates=ths,fuyao_benchmark=_ths(day,now,'benchmark',codes),
        comparable_finals=len(common),price_mismatches=sorted(c for c in common if abs(yz[c]-prices[c])>1e-6),
        without_youzi_full_market=None)


def _youzi_flow(cur,day,now,codes):
    out={}
    for kind in ('1min','daily','sector_fund_industry','sector_fund_concept'):
        api='youzi_'+('fund_' if kind in ('1min','daily') else '')+kind
        seen,body=_receipt(cur,day,api,now)
        if not seen or not isinstance(body,dict) or body.get('source_date')!=day:
            continue
        latest={}
        if kind=='1min':
            for c,series in body.get('series',{}).items():
                valid=[t for r in series if r.get('date')==day and number(r.get('main')) is not None
                       and (t:=_at(r.get('t'),day,seen))]
                if valid and _valid(c):
                    latest[c]=max(valid)
        else:
            for r in body.get('rows',[]):
                if (r.get('date')==day and _valid(r.get('code')) and
                       number(r.get('main' if kind=='daily' else 'net')) is not None and
                       (t:=_at(r.get('uptime') or r.get('update_time'),day,seen))):
                    latest[r['code']]=t
        out[kind]=dict(received_at=seen.isoformat(),dated=len(latest),
            latest_source=max(latest.values()).isoformat() if latest else None,
            candidate_coverage=len(set(codes)&latest.keys()) if kind in ('1min','daily') else None,
            within_120s=sum((now-t).total_seconds()<=120 for t in latest.values()))
    return out


FLOW = ('flow_main_inflow_rate_rank','flow_main_inflow_rank','flow_csrc_industry','flow_sector_map')


def _attempt(path,day,now):
    try:
        doc=json.loads(path.read_bytes())
        done=_at(doc.get('finished_at'),day,now)
        if not done:
            return None
        errors={}
        for key,reason in (doc.get('errors') or {}).items():
            if key not in FLOW:
                continue
            errors[key]=next((flag for word,flag in (
                ('最新日期','wrong_date'),('429','limited'),('时限','timeout'),
                ('超时','timeout'),('额度','quota'),('502','http_502')) if word in str(reason)), 'unavailable')
        return dict(finished=done.isoformat(),errors=errors)
    except (OSError,TypeError,ValueError,AttributeError):
        return None


def _flow_coverage(api, raw, seen, day, now, codes):
    from app.services.market_panels import stock_amount_ranking
    # A 3-day sector sum is not the candidate's intraday stock money flow.
    sector=api in ('flow_csrc_industry','flow_sector_map')
    valid=[r for r in raw if isinstance(r,dict) and r.get('dm') and r.get('mc')
           and r.get('source') in (None,'liangmai') and r.get('src') in (None,'liangmai')
           and (t:=row_time(r)) and t.date().isoformat()==day and t<=seen
           and number(r.get('net3') if sector else r.get('zljlr',r.get('jlr'))) is not None]
    if sector:
        by_id={r['dm']:row_time(r) for r in valid}
    else:
        stocks,_=stock_amount_ranking(valid,api)
        by_id={r['code']:quote_time(r['source_at']) for r in stocks if _valid(r['code']) and r['source_at']}
    fresh={c for c,at in by_id.items() if (now-at).total_seconds()<=300}
    return dict(dated=len(by_id),within_300s=len(fresh),received_at=seen.isoformat(),
                latest_source=max(by_id.values()).isoformat() if by_id else None,
                candidate_coverage=len(set(codes)&by_id.keys()) if not sector else None,
                fresh_candidate_codes=sorted(set(codes)&fresh) if not sector else None,
                window_days=3 if sector else 1)


def _flow_panel(path,day,now,codes):
    import pyarrow.parquet as pq
    # Never substitute an end-of-day or late backfill for a live receipt.
    try:
        with pq.ParquetFile(path) as reader:
            meta=reader.schema_arrow.metadata
            checked=_at(meta[b'checked_at'].decode(),day,now)
            if not checked or meta[b'day'].decode()!=day or meta[b'name']!=b'capital-flow':
                return None
            body=json.loads(meta[b'body'])
            if body.get('day')!=day or body.get('status') not in ('ready','partial'):
                return None
            ranking=body.get('stock_ranking') or {}
            data={}
            for row in reader.read(columns=['api','fetched_at','payload'],use_threads=False).to_pylist():
                api=row['api']
                seen=_at(row['fetched_at'],day,checked)
                if not seen or api not in FLOW:
                    continue
                if api.startswith('flow_main_') and (ranking.get('capture')!='gateway' or ranking.get('source_api')!=api):
                    continue
                data[api]=_flow_coverage(api,json.loads(row['payload']),seen,day,now,codes)
            return dict(at=checked.isoformat(),sources=data)
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return None


def _liangmai_flow(day,now,codes):
    base=Path(os.environ.get('GUANMAI_CHART_ROOT') or
              Path.home()/'.local/share/guanmai/warehouse/chart_bars').parent
    root=Path(os.environ.get('GUANMAI_SNAPSHOT_ROOT') or base/'snapshots')/day
    intraday=root/'intraday'
    hm=now.strftime('%H%M')
    slots=sorted((p for p in intraday.glob('[0-9][0-9][0-9][0-9]') if p.name<=hm),reverse=True)
    def latest(filename,read):
        for slot in slots:
            path=slot/filename
            if path.is_file() and (packet:=read(path)):
                return packet
    return dict(interval_seconds=300,
                latest_attempt=latest('capital-flow-attempt.json',lambda p:_attempt(p,day,now)),
                intraday=latest('capital-flow.parquet',lambda p:_flow_panel(p,day,now,codes)),
                eod=_flow_panel(root/'capital-flow_eod.parquet',day,now,codes) if hm>='1535' else None)


def sample(cur, day: str, now: datetime) -> dict:
    """Run with a read-only PostgreSQL cursor. No result means unknown, never a zero loss."""
    if now.tzinfo is None or now.astimezone(SH).date().isoformat()!=day:
        raise ValueError('Shanghai as-of must fall on the requested day')
    now=now.astimezone(SH)
    codes=candidate_codes(cur,day,now)
    lm=_liangmai_flow(day,now,codes)
    yz=_youzi_flow(cur,day,now,codes)
    return dict(auction=_auction(cur,day,now,codes),
                flow=dict(liangmai=lm,youzi=yz,without_youzi_sources=['liangmai'],
                          youzi_only_products=sorted(k for k,v in yz.items() if v['dated'])))
