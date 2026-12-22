"""Four frozen hypotheses, not an unrestricted parameter search."""
from app.services.evolved_research import assess
VERSION='hot-moderate-v2'
VARIANTS={'v1':'v1原规则','no_chase':'只增加不追价','soft_trend':'均线改为非必要条件','combined':'不追价＋取消均线硬门槛'}

def evaluate(f,variant):
    if variant not in VARIANTS:raise ValueError(variant)
    soft=variant in ('soft_trend','combined')
    a=assess(f,'context' if soft else 'complete')
    reasons=list(a['reasons'])
    if variant in ('no_chase','combined') and (f.get('chase') is None or f['chase']>0):reasons.append('参考买价高于首5分钟收盘，不追价')
    # Remove the trend score too, so the ablation cannot secretly retain this feature.
    score=a['score']-(15 if soft and f.get('trend_ok') else 0)
    return {'eligible':not reasons,'reasons':reasons,'score':score}

def select(rows,variant,calendar):
    from collections import defaultdict
    groups=defaultdict(list);ix={d:i for i,d in enumerate(calendar)}
    for r in rows:
        a=evaluate(r['features'],variant)
        if a['eligible']:groups[r['day']].append({**r,'score':a['score']})
    last={};picked=[]
    for day,rs in sorted(groups.items()):
        sectors={};count=0
        for r in sorted(rs,key=lambda r:(-r['score'],r['code'])):
            if r['code'] in last and ix[day]-last[r['code']]<=5:continue
            sector=r['features'].get('theme') or '未知'
            if count>=3 or sectors.get(sector,0)>=2:continue
            picked.append(r);last[r['code']]=ix[day];sectors[sector]=sectors.get(sector,0)+1;count+=1
    return picked
