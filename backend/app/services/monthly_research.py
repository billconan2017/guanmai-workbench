"""Calendar-month attribution from continuous NAV, never resets positions monthly."""
from collections import defaultdict


def monthly(result):
    groups=defaultdict(list)
    for point in result['curve']:
        groups[point['day'][:7]].append(point)
    prior=100000.; rows=[]
    for month,points in sorted(groups.items()):
        peak=prior; dd=0
        for point in points:
            peak=max(peak,point['nav']);dd=min(dd,(point['nav']/peak-1)*100)
        trades=[t for t in result['trades'] if t['exit'].startswith(month)]
        last=points[-1]['nav']
        rows.append(dict(month=month,return_pct=round((last/prior-1)*100,3),drawdown_pct=round(dd,3),closed=len(trades),win_rate=round(100*sum(t['pnl']>0 for t in trades)/len(trades),2) if trades else None,exposure_days=sum(p['positions']>0 for p in points),open_positions=points[-1]['positions']))
        prior=last
    return rows
