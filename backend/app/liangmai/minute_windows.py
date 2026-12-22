"""The VIP minute route returns at most one hour per request. Never bridge lunch."""
from app.liangmai.parsing import records


async def fetch_missing_minutes(upstream, full_code, missing, cutoff, ttl, *, publish=None):
    """Only request selected missing minutes, never >60 and never across lunch."""
    from collections import defaultdict
    from app.market_hours import time_grid
    output = []
    grid = time_grid(1)
    for day, needed in missing.items():
        needed = set(needed)
        prefix = day.replace('-', '')
        for block in (grid[1:61], grid[61:121], grid[121:181], grid[181:], grid[:1]):
            times = [hm for hm in block if hm in needed and prefix+hm.replace(':','')+'00'<=cutoff]
            if not times:
                continue
            st, et = (prefix+hm.replace(':','')+'00' for hm in (times[0], times[-1]))
            limit = block.index(times[-1]) - block.index(times[0]) + 1
            result = await upstream('kline_vip_history', dict(full_code=full_code, interval='1', cq='n',
                                    st=st, et=et, lt=limit), ttl=ttl)
            if not result.get('ok'):
                # Rate/credential failures apply to the remaining windows as well.
                if str(result.get('code')) in {'401','403','429','60036','token_missing'}:
                    return output
                continue
            allowed = {prefix+hm.replace(':','')+'00' for hm in times}
            grouped = defaultdict(list)
            for row in records(result.get('data')):
                stamp = str(row.get('t','')).replace('-','').replace(':','').replace(' ','').replace('T','')[:14]
                symbols = [str(row[k]).upper() for k in ('full_code','code','dm','ts_code','thsCode') if row.get(k)]
                if (stamp in allowed and all(s in (full_code,full_code.split('.')[0]) for s in symbols)
                        and str(row.get('interval',1))=='1' and str(row.get('cq','n'))=='n'):
                    grouped[stamp].append(row)
            rows = [group[0] for group in grouped.values()
                    if len({tuple(str(r.get(k)) for k in ('o','h','l','c','v','a','sf')) for r in group})==1]
            if rows and publish:
                await publish(day, rows)
            output.extend(rows)
    return output


async def fetch_minutes(upstream,full_code,days,cutoff,ttl):
    rows=[]
    for day in days:
        d=day.replace('-','')
        for start,end in [('093000','103000'),('103000','113000'),('130000','140000'),('140000','150000')]:
            left=d+start
            right=min(d+end,cutoff)
            if right<=left:
                continue
            result=await upstream('kline_vip_history',dict(full_code=full_code,interval='1',cq='n',
                                  st=left,et=right,lt=60),ttl=ttl)
            if result.get('ok'):
                for row in records(result.get('data')):
                    stamp=str(row.get('t','')).replace('-','').replace(':','').replace(' ','').replace('T','')[:14]
                    if left<stamp<=right or start=='093000' and stamp==left:
                        rows.append(row)
    return rows


async def fetch_window(params, upstream):
    from app.services.market_session import stored_calendar
    start,end=params['st'],params['et']
    days=sorted(d for d in set(await stored_calendar()) if start[:8]<=d.replace('-','')<=end[:8])
    if not days:
        return dict(ok=False,code='calendar_unknown')
    rows=await fetch_minutes(upstream,params['full_code'],days,end,0)
    return dict(ok=bool(rows),data=rows,code=0 if rows else 'no_verified_minutes')
