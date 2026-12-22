"""Read one actual morning audit and compare its frozen candidates with local 5m bars."""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timedelta
import json

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import records
from app.services import dynamic_entry, intraday_discovery, minute_bars
from app.services.data_evidence import SH, quote_time

LABELS = {
    'not_strong':'未转强', 'too_fast':'拉升过急', 'missing_bars':'缺K线',
    'verification':'核验失败', 'confirmed':'形态通过', 'processed':'已处理',
    'unknown':'旧审计未细分',
}


def window_gaps(bars, at):
    end=at.replace(minute=at.minute//5*5,second=0,microsecond=0)
    opening=end.replace(hour=9,minute=30)
    by_end={quote_time(b['t']):b for b in bars}
    missing=[]
    for i in reversed(range(4)):
        t=end-timedelta(minutes=5*i)
        if t<=opening:
            continue
        bar=by_end.get(t)
        if bar is None:
            # Label t is the exclusive right edge of [t-5,t): the covered start
            # minutes are t-5..t-1, all already elapsed once t<=at. Never claim
            # a minute at or after the decision instant.
            missing.extend((t-timedelta(minutes=n)).strftime('%H:%M') for n in range(5,0,-1)
                           if t-timedelta(minutes=n)<at)
        else:
            missing.extend(bar['missing_minutes'])
    return missing


def recorded_reason(decision, archived, at):
    reason = decision.get('reason', '')
    if decision.get('signal_issue') in LABELS:
        return decision['signal_issue']
    if decision.get('state') == 'bought':
        return 'confirmed'
    if decision.get('state') == 'processed':
        return 'processed'
    if '未转强或拉升过急' in reason:
        if archived and archived['status'] in ('ready','local'):
            bars = dynamic_entry.completed_bars(records(archived['payload']), at)
            if bars and (at-quote_time(bars[-1]['t'])).total_seconds() <= 360:
                last = bars[-1]
                if last['c'] <= last['o']:
                    return 'not_strong'
                if last['c']/last['o']-1 > .03:
                    return 'too_fast'
        return 'unknown'
    if reason in ('等待早盘转强形态','当前5分钟未转强，继续观察'):
        return 'not_strong'
    if '等待新鲜的完整5分钟线' in reason:
        return 'missing_bars'
    return 'verification'


def diagnose_shape(bars,at,meta):
    gate=dynamic_entry.signal(bars,at,bool(meta and meta['opening']=='true'))
    # A confirmed shape never implies a completed transaction. Keep registration
    # timing and the recorded market/account/sector checks separate.
    if gate['issue']=='confirmed' and meta and meta['origin']==intraday_discovery.MODEL:
        if (gate.get('setup') not in ('breakout','reclaim')
                or quote_time(gate['bar']['t'])-timedelta(minutes=5)<meta['created_at']):
            return {**gate,'issue':'verification','reason':'盘中新发现，等待入池后的完整确认K线'}
    return gate


async def diagnose_candidates(day, asof=None):
    """SELECT-only. Candidate IDs and original gate results come from one recorded round."""
    cutoff = quote_time(asof) if asof else datetime.now(SH)
    async with engine.connect() as conn:
        result = await conn.execute(text("""
            SELECT id, payload FROM wb_sim_audit
            WHERE day=:day AND (payload->>'asof')::timestamptz <= :at
              AND substring(payload->>'asof',12,5) BETWEEN '09:35' AND '11:29'
              AND jsonb_path_exists(payload,'$.decisions[*].signal_id')
            ORDER BY id DESC LIMIT 2
        """), {'day':day, 'at':cutoff})
        audits = result.mappings().all()
        if not audits:
            return {'day':day, 'status':'missing', 'reason':'截至指定时点无含候选的早盘实盘审计'}
        audit = audits[0]['payload']
        at = quote_time(audit['asof'])
        previous = quote_time(audits[1]['payload']['asof']) if len(audits)>1 else at.replace(hour=9,minute=30,second=0)
        decisions = [d for d in audit['decisions'] if d.get('signal_id') is not None]
        ids = [d['signal_id'] for d in decisions]
        db_signals = await conn.execute(text("""
            SELECT id, code, evidence->>'opening_eligible' AS opening,
                   evidence->>'origin' AS origin, created_at
            FROM wb_paper_signals WHERE trade_date=:day AND id=ANY(CAST(:ids AS bigint[]))
        """), {'day':day,'ids':ids})
        signals = {r['id']:r for r in db_signals.mappings()}
        apis = ['paper_morning_minute:'+d['code'] for d in decisions if '未转强或拉升过急' in d.get('reason','')]
        archived = {}
        if apis:
            prior = await conn.execute(text("""
                SELECT DISTINCT ON(api) api, status, payload, fetched_at
                FROM wb_evidence_history
                WHERE trade_date=:day AND api=ANY(CAST(:apis AS text[]))
                  AND fetched_at>:previous AND fetched_at<=:at
                ORDER BY api, fetched_at DESC, id DESC
            """), {'day':day,'apis':apis,'previous':previous,'at':at})
            archived = {r['api']:r for r in prior.mappings()}

    # The receipt cutoff and account decision timestamp are different clocks. Old
    # audits lack this field; show a labelled reconstruction at ledger time only.
    groups={}
    for decision in decisions:
        read_at=quote_time(decision.get('signal_inputs_asof'))
        if read_at and (read_at>at or read_at.date()!=at.date()):
            read_at=None
        groups.setdefault(read_at,[]).append(decision['code'])
    bars,execution={},{}
    for read_at,codes in groups.items():
        cutoff=read_at or at
        local=await minute_bars.bars5_many(codes,day,cutoff)
        bars.update(local)
        execution.update(await minute_bars.execution_bars5_many(codes,day,cutoff,snapshot=local))
    details = []
    for decision in decisions:
        code = decision['code']
        old = archived.get('paper_morning_minute:'+code)
        recorded = recorded_reason(decision, old, at)
        meta = signals.get(decision['signal_id'])
        local = bars[code]
        gate=diagnose_shape(local,at,meta)
        last = local[-1] if local else None
        resolved=execution[code]
        executed=diagnose_shape(resolved,at,meta)
        details.append({
            'signal_id':decision['signal_id'], 'code':code,'name':decision.get('name'),
            'recorded_class':LABELS[recorded], 'recorded_state':decision.get('state'),
            'signal_inputs_asof':decision.get('signal_inputs_asof'),
            'read_cutoff_recorded':bool(decision.get('signal_inputs_asof')),
            'recorded_stage':decision.get('entry_stage'), 'recorded_reason':decision.get('reason'),
            'recorded_source_at':old['fetched_at'].isoformat() if old else None,
            'snapshot_shape':LABELS[gate['issue']], 'snapshot_reason':gate['reason'],
            'execution_shape':LABELS[executed['issue']], 'execution_reason':executed['reason'],
            'execution_inputs':executed['inputs'], 'execution_bar':executed.get('bar'),
            'native_fill_count':sum(b.get('usable') and b['source'].partition(':')[0] in minute_bars.NATIVE_KEYS for b in executed['inputs']),
            'latest_bar':last,'missing_bars':gate.get('missing_bars',[]),
            'missing_minutes_last_4_bars':window_gaps(local,at),
        })
    recorded_count = Counter(d['recorded_class'] for d in details)
    snapshot_count = Counter(d['snapshot_shape'] for d in details)
    execution_count = Counter(d['execution_shape'] for d in details)
    return {'day':day,'status':'ready','audit_id':audits[0]['id'],'asof':at.isoformat(),
            'candidates':len(details),'recorded_confirmed':audit.get('confirmed'),
            'recorded':{label:recorded_count[label] for label in LABELS.values()},
            'snapshot_asof_shape_only':{label:snapshot_count[label] for label in LABELS.values()},
            'snapshot_missing_pct':round(100*snapshot_count['缺K线']/len(details),2) if details else None,
            'execution_asof_shape_only':{label:execution_count[label] for label in LABELS.values()},
            'execution_missing_pct':round(100*execution_count['缺K线']/len(details),2) if details else None,
            'execution_native_inputs':sum(d['native_fill_count'] for d in details),
            'details':details}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('day')
    parser.add_argument('--at',help='Shanghai time on selected day, e.g. 09:52:05.500')
    args = parser.parse_args()
    try:
        asof = datetime.fromisoformat(args.day+'T'+args.at).replace(tzinfo=SH) if args.at else None
        result = await diagnose_candidates(args.day, asof)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
