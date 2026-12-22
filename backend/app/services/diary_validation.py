"""Read completed offline experiments. Never start a study or order on an HTTP read."""
import asyncio
from collections import Counter, defaultdict
from functools import lru_cache
import json
from pathlib import Path
from statistics import median

HORIZONS = tuple(range(1,11))
MODES = ('auction','open')
SOURCES = ('archive','diary')
STUDY_DIR = Path(__file__).resolve().parents[3]/'data/research/diary_fills'


def avg(values):
    return round(sum(values)/len(values),4) if values else None


def curve(rows):
    if not rows:
        return []
    result=[]
    for i,h in enumerate(HORIZONS):
        by_day=defaultdict(list)
        values=[]
        for r in rows:
            ret=r['net'][i]
            by_day[r['entry']].append(ret)
            values.append(ret)
        result.append(dict(h=h, mean=avg(values), median=round(median(values),4),
                           daily=avg([avg(v) for v in by_day.values()]),
                           stress=avg([r['stress'][i] for r in rows]),
                           wins=sum(v>0 for v in values),
                           win_rate=round(100*sum(v>0 for v in values)/len(values),2),
                           delayed=sum(r['delay'][i]>0 for r in rows)))
    return result


def describe(key, spec, rows, cutoff):
    filled=[r for r in rows if r['status']=='模拟成交']
    ready=[r for r in filled if r.get('through') and r['through']<=cutoff]
    pending=sum(not r['due'] or r['due']>cutoff for r in filled)
    track=curve(ready)
    for i,point in enumerate(track):
        settled=[r['partial'][i] for r in filled if r['dates'][i] and r['dates'][i]<=cutoff]
        due=sum(len(r['targets'])>i and r['targets'][i]<=cutoff for r in filled)
        point.update(settled=len(settled),all_mean=avg(settled),unsettled=due-len(settled),
                     immature=len(filled)-due)
    best=max(track,key=lambda y:y['mean'],default=None)
    outcomes=Counter(r['status'] for r in rows)
    examples=[]
    for r in sorted(rows,key=lambda v:(v['entry'],v['code']),reverse=True)[:12]:
        item={k:r.get(k) for k in ('day','entry','code','name','phase','sector','height','auction','gap',
                                  'first','price','qty','buy_fee','status','match')}
        if r.get('through') and r['through']<=cutoff:
            item['net']=r['net']
            item['delay']=r['delay']
        examples.append(item)
    return dict(id=key,name=spec[0],rule=spec[1],signals=len(rows),filled=len(filled),
                common=len(ready),days=len({r['entry'] for r in ready}),pending=pending,
                unresolved=len(filled)-pending-len(ready),outcomes=dict(outcomes),
                matched=sum(r.get('match') is True for r in rows),matched_total=sum('match' in r for r in rows),
                curve=track,best=best,examples=examples)


def report_for(packet, day):
    meta=packet['meta']
    cutoff=min(day,meta['end'])
    # Rows are independent. Do not expose an exit, example outcome, or label
    # from beyond the selected day, including a T+10 blocked liquidation.
    rows=[r for r in packet['rows'] if r['entry']<=cutoff]
    groups=[describe(k,spec,[r for r in rows if r['group']==k],cutoff)
            for k,spec in meta['groups'].items()]
    return dict(day=day,cutoff=cutoff,execution_eligible=False,source=packet['source'],mode=packet['mode'],
                status='ready' if rows else 'missing',
                reason=None if rows else '所选日期以前没有这组历史样本',
                start=min((r['day'] for r in rows),default=None),
                last_entry=max((r['entry'] for r in rows),default=None),
                fees=meta['fees'],budget=meta['budget'],participation=meta['participation'],
                groups=groups)


@lru_cache(maxsize=4)
def _read(path, mtime):
    with path.open(encoding='utf-8') as f:
        return json.load(f)


@lru_cache(maxsize=16)
def _dated(path, mtime, day):
    return report_for(_read(path,mtime),day)


def local(day, source, mode):
    if mode not in MODES or source not in SOURCES:
        raise ValueError('不支持该研究窗口')
    path=STUDY_DIR/f'{source}-{mode}.json'
    try:
        return _dated(path,path.stat().st_mtime_ns,day)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return dict(day=day,status='missing',reason='本地历史验证报告缺失或不可读',execution_eligible=False)


async def report(day,source,mode):
    return await asyncio.to_thread(local,day,source,mode)
