"""Cross-sectional K0 statistics. A date, rather than a stock, is the independent observation."""
from collections import defaultdict
from math import isfinite, sqrt
from statistics import correlation, fmean, stdev


def ranks(values):
    order=sorted(range(len(values)),key=values.__getitem__)
    result=[0.]*len(order)
    i=0
    while i<len(order):
        j=i+1
        while j<len(order) and values[order[j]]==values[order[i]]:
            j+=1
        for at in order[i:j]:
            result[at]=(i+j-1)/2
        i=j
    return result


def rank_ic(rows):
    x,y=(ranks([r[k] for r in rows]) for k in ('predicted','actual'))
    if len(set(x))<2 or len(set(y))<2:
        return None
    return correlation(x,y)


def summarize(rows):
    groups=defaultdict(list)
    for r in rows:
        groups[r['day']].append(r)
    cuts={}
    for day,group in sorted(groups.items()):
        ic=rank_ic(group)
        # Fractional membership at a score tie prevents arbitrary ticker-order profits.
        ordered=sorted(group,key=lambda r:r['predicted'])
        n=len(ordered)
        sections=[(0,n*.2),(n*.2,n*.8),(n*.8,n)]
        totals=[0.,0.,0.]
        i=0
        while i<n:
            j=i+1
            while j<n and ordered[i]['predicted']==ordered[j]['predicted']:
                j+=1
            mean=fmean(r['actual'] for r in ordered[i:j])
            for k,(a,b) in enumerate(sections):
                totals[k]+=max(0.,min(b,j)-max(a,i))*mean
            i=j
        bottom,middle,top=[v/(b-a) for v,(a,b) in zip(totals,sections)]
        cuts[day]=dict(n=n,ic=ic,bottom=bottom,middle=middle,top=top,
                       top_excess=top-fmean(r['actual'] for r in group))
    ics=[v['ic'] for v in cuts.values() if v['ic'] is not None]
    sd=stdev(ics) if len(ics)>=2 else 0
    sign=lambda v:(v>0)-(v<0)
    return dict(n=len(rows),cuts=cuts,ic=fmean(ics) if ics else None,
                t=fmean(ics)*sqrt(len(ics))/sd if sd>0 else None,
                positive_fraction=sum(i>0 for i in ics)/len(ics) if ics else None,
                direction_accuracy=fmean(sign(r['predicted'])==sign(r['actual']) for r in rows) if rows else None,
                **{k:fmean(v[k] for v in cuts.values()) if cuts else None for k in ('bottom','middle','top','top_excess')})


def market_regime(n):
    return None if n is None else '<30' if n<30 else '>80' if n>80 else '30–80'


def analyze(rows,bench,peak_gib,expected_days):
    out={}
    for h in (5,10):
        group=[r for r in rows if r['horizon']==h and all(isfinite(r[k]) for k in ('predicted','actual'))]
        out[h]=summarize(group)
        for field in ('industry','regime'):
            sets=defaultdict(list)
            for row in group:
                if row.get(field):
                    sets[row[field]].append(row)
            out[h]['by_'+field]={k:summarize(v) for k,v in sorted(sets.items())}
            out[h][field+'_missing']=sum(not r.get(field) for r in group)
    five,ten=out[5],out[10]
    def meets(v,t):
        return v is not None and v>=t
    checks=dict(ic_5=meets(five['ic'],.03),t_5=meets(five['t'],2),ic_10=meets(ten['ic'],.05),
                monotonic=five['n']>0 and five['top']>five['middle']>five['bottom'],
                excess=meets(five['top_excess'],.01),
                latency=all((h,b) in bench and bench[h,b]<=.5 for h in (5,10) for b in (1,8,16)),
                gpu=peak_gib is not None and peak_gib<=10)
    complete=all(set(out[h]['cuts'])==set(expected_days) and
                 all(c['n']==300 and c['ic'] is not None for c in out[h]['cuts'].values()) and
                 not out[h]['regime_missing'] and not out[h]['industry_missing'] for h in (5,10))
    return dict(horizons=out,checks=checks,complete=complete,pass_k0=complete and all(checks.values()),
                validation='通过离线 K0' if complete and all(checks.values()) else '仅参考列，不进评分')
