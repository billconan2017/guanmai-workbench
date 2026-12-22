"""Offline transport timing replay. No synthetic quote, placement or forecast."""
import argparse
from collections import Counter
import csv
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.liangmai.sampling_window import sampling_window, OPENING_SECONDS, STANDBY_MIN_SECONDS
from app.liangmai.snapshot_circuit import BACKOFF
from app.services.data_evidence import SH


def stamp(row, key):
    value=datetime.fromisoformat(row[key])
    if not value.tzinfo:
        raise ValueError('timezone required')
    return value.astimezone(SH)


def replay(rows):
    """At the recorded starts, would the latency budget reject a prior success?"""
    counts=Counter()
    history=[]
    seen=set()
    for row in rows:
        first,last,received=(stamp(row,k) for k in ('first_attempt_at','last_attempt_at','observed_at'))
        if not first <= last <= received or row['evidence_id'] in seen:
            raise ValueError('invalid receipt chronology or duplicate receipt')
        seen.add(row['evidence_id'])
        deadline=sampling_window(first)
        if not deadline:
            raise ValueError('not a continuous session start')
        quality=row['quality']
        seconds=(received-first).total_seconds()
        spare=(deadline.finish_by-received).total_seconds()
        permit=row['standby']=='0' or last<deadline.standby_before()
        within=permit and spare>=0
        counts[quality]+=1
        counts[quality+'_within_budget']+=within
        counts[quality+'_cut_at_58s']+=seconds>OPENING_SECONDS
        history.append(dict(evidence_id=row['evidence_id'],first=first.isoformat(),quality=quality,
            elapsed=round(seconds,3),standby_permitted=permit,deadline=deadline.finish_by.isoformat(),
            spare=round(spare,3),within_budget=within))
    return dict(counts=dict(counts),total=len(seen),rounds=history)


def opening_scenario(rows, fixed=False):
    """Shift durations, never source timestamps, to the opening schedule.

    Starts with the actual sequence of opening costs. Do not extrapolate
    unobserved market responses after that sequence runs out.
    """
    next_at=None
    fails=0
    result=[]
    for row in sorted(rows,key=lambda r:r['first_attempt_at']):
        t=stamp(row,'first_attempt_at')
        if t.hour!=9 or t.minute<30:
            continue
        if next_at is None:
            next_at=t.replace(minute=30,second=20,microsecond=0)
        if next_at.hour!=9:
            break
        next_at=max(next_at,next_at.replace(second=20,microsecond=0))
        slot=next_at.replace(second=20,microsecond=0)+timedelta(minutes=1)
        window=sampling_window(next_at)
        finish=window.finish_by
        if fixed:
            finish=min(finish,slot-timedelta(seconds=2))
        elapsed=stamp(row,'observed_at')-t
        first_leg=stamp(row,'last_attempt_at')-t
        switched=row['standby']=='1'
        standby=min(window.standby_before(),finish-timedelta(seconds=STANDBY_MIN_SECONDS))
        permitted=not switched or (fails<2 and next_at+first_leg<standby)
        fit=permitted and next_at+elapsed<=finish
        received=min(finish,next_at+(elapsed if permitted else first_leg))
        ok=fit and row['quality']=='ok'
        fails=0 if ok else fails+1
        wait=BACKOFF[min(fails,len(BACKOFF))-1] if fails else 0
        result.append(dict(index=row['evidence_id'],start=next_at.isoformat(),quality=row['quality'],
                           retained_success=ok,cut_early=not fit,backoff=wait))
        next_at=max(slot,received+timedelta(seconds=wait))
    return dict(rows=result,total=len(result),retained=sum(r['retained_success'] for r in result),
                initial_cooldowns=sum(r['backoff']==180 for r in result))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--rounds',required=True,type=Path,help='sanitized matched transport CSV')
    p.add_argument('--out',required=True,type=Path)
    args=p.parse_args()
    with args.rounds.open(encoding='utf-8-sig') as f:
        rows=list(csv.DictReader(f))
    if len({stamp(r,'first_attempt_at').date() for r in rows})!=1:
        p.error('supply one exchange day per replay')
    report=replay(rows)
    report.update(opening=opening_scenario(rows), fixed_cutoff=opening_scenario(rows,True),
                  scope='仅检验历史耗时是否容得下，不重造报价。切备首发按当日日志反推，未模拟额外排队。')
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(report['counts'])
    for name in ('fixed_cutoff','opening'):
        print(name,{k:v for k,v in report[name].items() if k!='rows'})


if __name__=='__main__':
    main()
