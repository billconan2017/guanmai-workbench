"""Read-only matched paper-account experiment. No broker or production ledger writer.

Use original receipt IDs/timestamps for the exact market gate. Separate
in-memory accounts shares the same local quote proxies. Never infer a fill from
a passed gate. Never use the baseline account's later orders as treatment data.
"""
from __future__ import annotations

import copy
from collections import Counter, defaultdict

from app.liangmai.parsing import snapshot_records, records, source_date, number
from app.services import dynamic_entry, intraday_discovery, minute_bars as mb, paper_account as paper
from app.services.data_evidence import SH, quote_time
from scripts.rolling_evidence import read_sample

LM = 'market_snapshot_all'
YZ = 'market_snapshot_youzi'
LM_APIS = {'kline_vip_history','kline_history','quote_bars_history','market_bj_kline','kline_latest'}
LIMIT_SOURCES = {'local_close_snapshot_crosscheck','rule_crosschecked_pool','local_daily_file',
                 'basic_stock_instrument','kline_stop_price_history'}
FIELDS = ('sample','breadth_pct','allowed','data_issue','youzi_sample','reason')
ROLLING = 'no_youzi_rolling'
ARMS = ('normal','no_youzi','strict',ROLLING)


def safe_source(record):
    # The archive's API is the primary source identity. Reject contradictory
    # row-level tags, including a previously merged third-party observation.
    return all(not record.get(k) or record[k] in
               ('liangmai','market_quote','market_quote_multi','market_quote_all','market_snapshot_all')
               for k in ('source','source_api','src','_quote_api'))


def history(cur, day, names, at):
    if not names:
        return {}
    cur.execute("""SELECT h.api,h.status,h.fetched_at,h.payload FROM unnest(%s::text[]) k(api)
        CROSS JOIN LATERAL (SELECT api,status,fetched_at,payload FROM wb_evidence_history
          WHERE trade_date=%s AND api=k.api AND fetched_at<=%s
          ORDER BY fetched_at DESC,id DESC LIMIT 1) h""",(list(names),day,at))
    return {api:dict(status=status,fetched_at=seen,payload=body) for api,status,seen,body in cur.fetchall()
            if seen.astimezone(SH).date()==at.date() and seen<=at}


def audit_rounds(cur, day, after, until):
    cur.execute("""SELECT id,payload->>'asof',payload->'market',payload->'decisions',
                     payload->>'buys',payload->>'sells'
        FROM wb_sim_audit WHERE day=%s AND id>%s AND created_at<=%s
        AND substring(payload->>'asof',12,5) BETWEEN '09:30' AND '15:00'
        ORDER BY id""",(day,after,until))
    for key,stamp,market,decisions,buys,sells in cur.fetchall():
        at=quote_time(stamp)
        if at and at.date().isoformat()==day and at<=until and paper.market_open(at):
            yield dict(id=key,at=at,market=market or {},decisions=decisions or [],
                       buys=int(buys or 0),sells=int(sells or 0))


def _exact(cur, day, api, stamp, at):
    if not stamp:
        return {}
    when=quote_time(stamp)
    if not when or when>at or when.date()!=at.date():
        return None
    cur.execute("""SELECT id,status,payload FROM wb_evidence_history
                   WHERE trade_date=%s AND api=%s AND fetched_at=%s LIMIT 2""",(day,api,when))
    results=cur.fetchall()
    if len(results)!=1:
        return None
    key,status,body=results[0]
    return dict(receipt=key,status=status,fetched_at=when,
                payload=body if status in ('ready','local') else [])


def _rolling_comparison(at,full,without,lm_rows,yz):
    """Change only breadth. Never put these extra prices into execution packets."""
    arm,combined=without,full
    try:
        extra,meta=read_sample(at)
        stamp=quote_time(meta.get('latest_at'))
        status=meta['status']
        if status not in ('ok','missing','error') or (status=='ok' and
                (not stamp or stamp>at or stamp.date()!=at.date())):
            raise ValueError('invalid rolling receipt')
        info=dict(status=status,batches=int(meta['batches']),latest_at=stamp.isoformat() if stamp else None)
        rows=snapshot_records(extra) if status=='ok' and info['batches']>0 else []
        if any(not safe_source(r) for r in rows):
            raise ValueError('unverified rolling source')
        info.update(sample_rows=len(rows),used=bool(rows and without.get('data_issue')))
        if info['used']:
            # market_gate itself filters invalid samples, picks the newest
            # source clock per code, and prefers the last LM row on a tie.
            # Append native LM last. Keep the original YZ packet separate.
            packet=dict(status='local',payload=[*rows,*lm_rows])
            arm=paper.market_gate({LM:packet},at)
            if full.get('data_issue'):
                combined=paper.market_gate({LM:packet,YZ:yz},at)
    except Exception as exc:
        arm,combined=without,full
        info=dict(status='error',error_type=type(exc).__name__,batches=0,
                  latest_at=None,sample_rows=0,used=False)
    info['added']=arm['sample']-without['sample']
    return {ROLLING:{k:arm.get(k) for k in FIELDS},'rolling_evidence':info,
            'normal_rolling':{k:combined.get(k) for k in FIELDS}}


def gate_pair(cur,day,audit,*,include_rolling=False):
    """Recompute on two contemporaneous unblended packets and check the actual audit."""
    at=audit['at']
    actual=audit['market']
    lm=_exact(cur,day,LM,actual.get('snapshot_updated_at'),at)
    yz=_exact(cur,day,YZ,actual.get('youzi_updated_at'),at)
    if lm is None or yz is None or not actual or 'youzi_sample' not in actual:
        return dict(status='missing_receipt'),None
    if lm and actual.get('snapshot_status')=='local':
        lm['status']='local'
    rows=snapshot_records(lm.get('payload'))
    if any(not safe_source(row) for row in rows):
        return dict(status='unverified_source'),None
    full=paper.market_gate({LM:lm,YZ:yz},at)
    without=paper.market_gate({LM:lm},at)
    match=all(full.get(k)==actual.get(k) for k in
              ('sample','allowed','breadth_pct','youzi_sample','raw_n','youzi_raw_n'))
    result=dict(status='compared' if match else 'baseline_mismatch',
                receipt_ids=[lm.get('receipt'),yz.get('receipt')],
                normal={k:full.get(k) for k in FIELDS},without_youzi={k:without.get(k) for k in FIELDS})
    if not match:
        return result,None
    if include_rolling:
        result.update(_rolling_comparison(at,full,without,rows,yz))
    stages={'market','sector','quote','limits','price'}
    reached=[d for d in audit['decisions'] if d.get('entry_stage') in stages or d.get('state')=='bought']
    result.update(lost=full['allowed'] and not without['allowed'],
                  gained=without['allowed'] and not full['allowed'],
                  market_checked=sorted({d['code'] for d in reached}),
                  next_checks=[dict(code=d['code'],stage=d.get('entry_stage'),state=d.get('state'),
                                    reason=d.get('reason')) for d in reached if full['allowed']!=without['allowed']],
                  actual_bought=sorted({d['code'] for d in audit['decisions'] if d.get('state')=='bought'}),
                  sell_blocks=[dict(code=d.get('code'),reason=d['exit_blocker'])
                               for d in audit['decisions'] if d.get('exit_blocker')])
    return result,(full,without,rows)


def signals(cur,day,at):
    # These two origins are registered from the frozen local review + Liangmai
    # auction rankings and the Liangmai-only live discovery path, respectively.
    cur.execute("""SELECT id,code,name,strategy,trade_date,created_at,evidence FROM wb_paper_signals
        WHERE trade_date=%s AND strategy=%s AND created_at<=%s
        ORDER BY (evidence->>'rank')::int,id""",(day,dynamic_entry.STRATEGY,at))
    result=[]
    for key,code,name,strategy,td,created,evidence in cur.fetchall():
        if created.astimezone(SH).date()!=at.date() or evidence.get('origin') not in (
                'prospective', intraday_discovery.MODEL):
            continue
        result.append(dict(id=key,code=code,name=name,strategy=strategy,trade_date=str(td),
                           created_at=created.isoformat(),evidence=evidence))
    return result


def _native(cur,codes,day,at):
    if not codes:
        return {}
    keys=[k+':'+c for c in codes for k in mb.NATIVE_KEYS]
    cur.execute("""WITH bars AS (
            SELECT e.id,e.api,e.fetched_at,b.v->>'t' stamp,
              CASE WHEN count(DISTINCT b.v)=1 THEN (array_agg(b.v))[1] END AS bar
            FROM wb_evidence_history e CROSS JOIN LATERAL jsonb_array_elements(
              CASE WHEN jsonb_typeof(e.payload)='array' THEN e.payload ELSE '[]'::jsonb END) b(v)
            WHERE trade_date=%s AND api=ANY(%s) AND status='ready' AND fetched_at BETWEEN %s AND %s
            GROUP BY e.id,e.api,e.fetched_at,b.v->>'t')
        SELECT DISTINCT ON (api,stamp) id,api,fetched_at,bar FROM bars
        ORDER BY api,stamp,fetched_at DESC,id DESC""",(day,keys,at.replace(hour=0,minute=0,second=0,microsecond=0),at))
    versions=defaultdict(list)
    for key,api,fetched,bar in cur.fetchall():
        code=api.split(':')[1]
        b=mb.native_bar(code,dict(evidence_id=key,api=api,fetched_at=fetched,bar=bar),at.date(),at)
        if b:
            versions[code,b['t']].append(b)
    result=defaultdict(dict)
    for (code,t),bars in versions.items():
        if len({tuple(b[k] for k in ('o','h','l','c','v')) for b in bars})==1:
            result[code][t]=max(bars,key=lambda b:(b['observed_at'],b['native_evidence_id']))
    return result


def _raw(cur,day,codes,at):
    # Production inserts accepted LM snapshot observations as quality=ok;
    # third-party fills have different quality and batch types. Fail closed.
    cur.execute("""SELECT code,minute,open,high,low,price,volume,amount,source_at,observed_at,quality
        FROM wb_market_minute m WHERE m.trade_date=%s AND code=ANY(%s) AND quality='ok'
        AND batch_id=to_char(m.observed_at AT TIME ZONE 'Asia/Shanghai','HH24MISS')
        AND m.observed_at IN (SELECT r.observed_at FROM wb_feed_receipt r
            JOIN wb_evidence_history e ON e.id=r.evidence_id
            WHERE r.trade_date=%s AND e.api='market_snapshot_all' AND e.status='ready')
        AND minute<=%s AND source_at<=%s AND observed_at<=%s
        ORDER BY code,minute""",(day,codes,day,at,at,at))
    return _group(cur)


def _group(cur):
    names=[d.name for d in cur.description]
    out=defaultdict(list)
    for row in cur.fetchall():
        out[row[0]].append(dict(zip(names,row)))
    return out


def _inputs(cur,day,at,codes):
    raw=_raw(cur,day,codes,at)
    cur.execute("""SELECT DISTINCT ON(code,minute) code,minute,open,high,low,price,volume_lots,amount,source_api,observed_at
        FROM wb_market_minute_calibration WHERE trade_date=%s AND code=ANY(%s) AND quality='calibrated'
        AND source_api=ANY(%s) AND observed_at<=%s AND minute<=%s ORDER BY code,minute,observed_at DESC""",
        (day,codes,sorted(LM_APIS | {'local_parquet:'+k for k in LM_APIS}),at,at))
    cal=defaultdict(list)
    for code,stamp,o,h,l,c,v,a,src,received in cur.fetchall():
        cal[code].append(dict(t=stamp.astimezone(SH).strftime('%Y-%m-%d %H:%M:%S'),
            o=number(o),h=number(h),l=number(l),c=number(c),v=number(v),amount=number(a),
            source=src,quality='calibrated',source_at=stamp.isoformat(),observed_at=received.isoformat()))
    native=_native(cur,codes,day,at)
    out={}
    for code in codes:
        one=mb.one_minute_rows(raw[code],cal[code],day,at)
        five=mb.five_from_minutes(mb.aggregate(raw[code],day,at),one,day,at)
        out[code]=dict(minutes=mb.merge_execution_bars(five,native.get(code,{})),minutes1=one,
                       minutes_observed_at=at.isoformat(),minute_source='snapshot')
    return out


def allowed_band(b,day,at,strict):
    if not isinstance(b,dict) or source_date(b.get('t'))!=day:
        return False
    for k in ('observed_at','quote_at','public_at'):
        if b.get(k) and not (quote_time(b[k]) and quote_time(b[k])<=at):
            return False
    src=b.get('source') or 'kline_stop_price_history'
    if src=='local_limit_receipt':
        src=b.get('original_source')
    return src in LIMIT_SOURCES or (not strict and src=='tencent_quote_crosschecked')


def packets(cur,day,audit,candidates,held,quotes,calendar):
    at=audit['at']
    stamps=[quote_time(d['signal_inputs_asof']) for d in audit['decisions'] if d.get('signal_inputs_asof')]
    cutoff=min((t for t in stamps if t and t.date()==at.date() and t<=at),default=at)
    target=[c['code'] for c in candidates] if at.strftime('%H:%M')<'11:30' else []
    codes=sorted(set(target)|held)
    if not codes:
        return {},{}
    observed=history(cur,day,['stockpool_broken_board','stockpool_limit_up']+
                     [prefix+c for c in codes for prefix in ('market_quote:','paper_live_limits:')],at)
    tagged={r['code']:r for r in quotes if r['code'] in codes}
    out=_inputs(cur,day,cutoff,target) if target else {}
    # Same missing-volume fallback inputs, from the five preceding sessions.
    need=[]
    for candidate in candidates:
        code=candidate['code']
        if code in out:
            out[code]['sector']=dynamic_entry.sector_gate(observed,candidate['evidence']['row'].get('industry'),at)
            completed=dynamic_entry.completed_bars(out[code]['minutes'],at)
            if len(completed)>=4 and any(number(b.get('v')) is None for b in completed[-4:]):
                need.append(code)
    if need:
        for prev in sorted(d for d in calendar if d<day)[-5:]:
            grouped=_raw(cur,prev,need,at)
            for code in need:
                out[code].setdefault('fallback_days',{})[prev]=grouped[code]
    for code in codes:
        pkt=out.setdefault(code,{})
        rows=snapshot_records(observed.get('market_quote:'+code,{}).get('payload'))
        choices=[r for r in [*rows,tagged.get(code)] if r and r['code']==code and safe_source(r) and paper.fresh(r,at)]
        if choices:
            pkt['quote']=max(choices,key=lambda r:quote_time(r['t']))
        item=observed.get('paper_live_limits:'+code,{})
        pkt['limits']=[b for b in records(item.get('payload')) if allowed_band(b,day,at,False)]
    strict={code:{**p,'limits':[b for b in p['limits'] if allowed_band(b,day,at,True)]}
            for code,p in out.items()}
    return out,strict


def held_codes(state):
    return {p['code'] for p in state.get('positions',[]) if not p.get('closed_at')}


def simulate(states,at,calendar,candidates,inputs,strict_inputs,markets):
    """All transitions commit together to RAM, or none. Use the unchanged reference functions."""
    results={}
    updated={}
    for arm,book in states.items():
        bundle=strict_inputs if arm=='strict' else inputs
        market=markets[0 if arm=='normal' else 1]
        if arm==ROLLING and len(markets)>2:
            market=markets[2]
        nxt,daily=paper.advance(book,at,calendar,candidates,copy.deepcopy(bundle),market)
        orders=nxt['orders'][len(book['orders']):]
        decisions=daily['decisions']
        results[arm]=dict(confirmed=daily['confirmed'],
            states=dict(Counter(d['state'] for d in decisions)),
            blocked=[dict(code=d['code'],stage=d.get('entry_stage','exit'),reason=d.get('reason'))
                     for d in decisions if d.get('entry_stage') in ('market','sector','quote','limits','price')
                     or d.get('exit_blocker') or d.get('state')=='blocked'],
            actions=[dict(code=o['code'],side=o['side'],action=o.get('action')) for o in orders],
            missing_marks=len(daily['stale_codes']))
        updated[arm]=nxt
    states.update(updated)
    return results


class PaperTrial:
    def __init__(self,initial):
        self.states={k:copy.deepcopy(initial) for k in ARMS} if initial else {}

    def run(self,cur,day,audit,calendar):
        result,matched=gate_pair(cur,day,audit,include_rolling=True)
        info=dict(id=audit['id'],at=audit['at'].isoformat(),gate=result,
                  actual_cumulative=dict(buy=audit['buys'],sell=audit['sells']))
        if matched is None or not self.states:
            return info
        full,without,quotes=matched
        candidates=signals(cur,day,audit['at'])
        held=set().union(*(held_codes(s) for s in self.states.values()))
        normal,strict=packets(cur,day,audit,candidates,held,quotes,calendar)
        info.update(candidates=len(candidates),held=len(held),requested_quotes=len(normal),quote_basis='LM local proxies, not order prices',
                    quoted=sum('quote' in p for p in normal.values()),
                    limits=sum(bool(p['limits']) for p in normal.values()),
                    other_limits_removed=sum(p['limits']!=strict[c]['limits'] for c,p in normal.items()))
        info['simulation']=simulate(self.states,audit['at'],calendar,candidates,normal,strict,(full,without,result[ROLLING]))
        return info
