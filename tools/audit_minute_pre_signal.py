"""Read-only minute replay with an explicitly identified original audit cohort."""
import argparse
import asyncio
from collections import Counter
from datetime import timedelta
import json
from pathlib import Path

from sqlalchemy import text
from app.database import engine
from app.services.data_evidence import quote_time
from app.services import dynamic_entry, minute_bars


async def audit(day,asof,cohort_at=None,*,receipts=False):
    cohort_at=cohort_at or asof
    async with engine.connect() as conn:
        row=(await conn.execute(text("""SELECT id,payload FROM wb_sim_audit
            WHERE day=:day AND (payload->>'asof')::timestamptz<=:at
            AND jsonb_path_exists(payload,'$.decisions[*].signal_id') ORDER BY id DESC LIMIT 1"""),
            dict(day=day,at=cohort_at))).mappings().first()
        if not row:
            return dict(status='missing',day=day,asof=asof.isoformat(),reason='截至样本截点无带候选ID的原始轮次')
        cohort={d['code']:d for d in row['payload']['decisions'] if 'signal_id' in d}
        created=dict((await conn.execute(text("""SELECT id,created_at FROM wb_paper_signals
                     WHERE trade_date=:day AND id=ANY(CAST(:ids AS bigint[]))"""),
                     dict(day=day,ids=[d['signal_id'] for d in cohort.values()]))).all())
    one=await minute_bars.bars1_many(cohort,day,asof)
    stored_counts={code:len(points) for code,points in one.items()}
    receipt_count=0
    if receipts:
        # SELECT-only projection of seed_local(), using each *original* received
        # timestamp and producer-bound unadjusted kline_vip_history 1m key.
        from app.services.quote_calibrate import normalized_minutes
        keymap={'chart_intraday_1:'+code:code for code in cohort}
        async with engine.connect() as db:
            versions=(await db.execute(text("""SELECT id,api,payload,fetched_at FROM wb_evidence_history
                     WHERE trade_date=:day AND api=ANY(CAST(:keys AS text[])) AND status='ready'
                     AND fetched_at<=:asof ORDER BY fetched_at,id"""),
                     dict(day=day,keys=list(keymap),asof=asof))).mappings().all()
        receipt_count=len(versions)
        projected={code:{quote_time(b['t']):b for b in points} for code,points in one.items()}
        for receipt in versions:
            code=keymap[receipt['api']]
            seen=quote_time(receipt['fetched_at'])
            if seen.date()!=asof.date():
                continue
            raw=normalized_minutes(code,receipt['payload'],'kline_vip_history',seen,latest_only=False)
            calibrated=[dict(t=r['minute'],observed_at=seen.isoformat(),source_at=r['minute'],quality='calibrated',
                source=r['source_api'],evidence_id=receipt['id'],o=r['open'],h=r['high'],l=r['low'],c=r['price'],
                v=r['volume_lots'],amount=r['amount']) for r in raw]
            for bar in minute_bars.one_minute_rows([],calibrated,day,asof):
                t=quote_time(bar['t'])
                prev=projected[code].get(t)
                if not prev or prev['quality']!='calibrated' or quote_time(prev['observed_at'])<=seen:
                    projected[code][t]=bar
        one={code:[bars[t] for t in sorted(bars)] for code,bars in projected.items()}
    details=[]
    end=asof.replace(second=0,microsecond=0)
    ends=[end-timedelta(minutes=i) for i in (2,1,0)]
    for code,decision in cohort.items():
        bars=one[code]
        pre=dynamic_entry.pre_signal(bars,asof)
        by_time={quote_time(b['t']):b for b in bars}
        t=quote_time(created.get(decision['signal_id']))
        minute_changes=[]
        for when in ends:
            b=by_time.get(when)
            minute_changes.append(dict(end=when.strftime('%H:%M'),
                change_pct=round((b['c']/b['o']-1)*100,5) if b else None,
                volume=b['v'] if b else None,volume_basis=b.get('volume_basis') if b else None,
                source=b.get('source') if b else None,evidence_id=b.get('evidence_id') if b else None,observed_at=b.get('observed_at') if b else None))
        first,last=by_time.get(ends[0]),by_time.get(ends[-1])
        change3=(round(100*(last['c']/first['o']-1),5) if first and last and all(t in by_time for t in ends) else None)
        details.append(dict(code=code,name=decision.get('name'),signal_id=decision['signal_id'],
            known_candidate_at_asof=bool(t and t<=asof),created_at=t.isoformat() if t else None,
            stored_bars1=stored_counts[code],available_bars=len(bars),three_minute_change_pct=change3,minutes=minute_changes,pre_signal=pre))
    return dict(status='ready',day=day,asof=asof.isoformat(),read_mode='recorded_receipts_projection' if receipts else 'stored_bars1',
        original_receipts=receipt_count if receipts else None,cohort_audit_id=row['id'],
        cohort_recorded_at=row['payload']['asof'],retrospective_cohort=quote_time(row['payload']['asof'])>asof,
        candidate_count=len(details),known_candidates=sum(d['known_candidate_at_asof'] for d in details),
        bars1_counts=dict(Counter(d['available_bars'] for d in details)),
        pre_matches=sum(d['pre_signal']['matched'] and d['known_candidate_at_asof'] for d in details),
        minute_end_labels=[t.strftime('%H:%M') for t in ends],details=details)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--day',required=True)
    p.add_argument('--at',default='09:33:00')
    p.add_argument('--cohort-at')
    p.add_argument('--output',type=Path)
    p.add_argument('--receipts',action='store_true')
    args=p.parse_args()
    data=asyncio.run(audit(args.day,quote_time(args.day+' '+args.at),
                            quote_time(args.day+' '+args.cohort_at) if args.cohort_at else None,receipts=args.receipts))
    raw=json.dumps(data,indent=2,ensure_ascii=False)
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(raw)
        print(json.dumps({k:v for k,v in data.items() if k!='details'},ensure_ascii=False))
    else:
        print(raw)
