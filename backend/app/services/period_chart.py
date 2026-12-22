"""Calendar-period price charts, checked against one forward-adjusted daily revision."""
import asyncio
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.liangmai.client import liangmai
from app.liangmai.parsing import number, records, source_date
from app.services import daily_warehouse
from app.services.data_evidence import SH
from app.services.history_catalog import chart_cutoff
from app.services.market_session import stored_calendar

INTERVAL = {'week':'w','month':'m','year':'y'}
NAMES = {short:name for name,short in INTERVAL.items()}
# Ten thousand sessions reach before the earliest currently traded mainland A shares.
DAILY_LIMIT = 10000


def period_bounds(stamp, period):
    if period=='week':
        start=stamp-timedelta(days=stamp.weekday())
        return start,start+timedelta(days=6)
    if period=='month':
        return stamp.replace(day=1),stamp.replace(day=monthrange(stamp.year,stamp.month)[1])
    return stamp.replace(month=1,day=1),stamp.replace(month=12,day=31)


def valid_prices(row):
    prices=[number(row.get(k)) for k in ('l','o','c','h')]
    return all(p is not None and p>0 for p in prices) and prices[0]<=min(prices[1:3])<=max(prices[1:3])<=prices[3]


def volume_sum(rows, key):
    values=[number(b.get(key)) for b in rows]
    if any(v is None or v<0 for v in values):
        return None
    return float(sum(Decimal(str(v)) for v in values))


def matches(native, aggregate):
    # The two calls may straddle a provider revision. Never use unverified values.
    for key in ('o','c','h','l','pc','v','a'):
        actual=number(native.get(key))
        expected=aggregate[key]
        if actual is None or expected is None or abs(actual-expected)>.005:
            return False
    return True


def build_periods(daily, native, period, end, calendar):
    observed={}
    conflicts=set()
    for row in records(daily):
        day=source_date(row.get('t'))
        if not day or day>end:
            continue
        if day in observed and row!=observed[day]:
            conflicts.add(day)
        else:
            observed[day]=row
    groups=defaultdict(list)
    missing=set(conflicts)
    for day,row in sorted(observed.items()):
        if day in conflicts or number(row.get('sf'))==1:
            continue
        if not valid_prices(row) or number(row.get('v'))==0:
            missing.add(day)
            continue
        groups[period_bounds(date.fromisoformat(day),period)].append((day,row))
    if not groups:
        return [],0,0
    source_periods={}
    for row in records(native):
        day=source_date(row.get('t'))
        if day and day<=end and valid_prices(row):
            key=period_bounds(date.fromisoformat(day),period)
            source_periods[key]=row if key not in source_periods else {}
    available_days=sorted(observed)
    first,last=available_days[0],available_days[-1]
    sessions={s for s in calendar if source_date(s)==s}
    # A missing exchange session inside the visible revision is not assumed suspended.
    missing.update(d for d in sessions if first<=d<=end and d not in observed)
    items=[]
    verified=[]
    mismatches=0
    for (start,finish),entries in groups.items():
        days,rows=zip(*entries)
        lo,hi=start.isoformat(),finish.isoformat()
        reasons=[]
        if start<=date.fromisoformat(first)<=finish and first>lo:
            earlier_known=any(lo<=s<first for s in sessions)
            if earlier_known or (not any(lo<=s<=hi for s in sessions) and
                                 any((start+timedelta(days=i)).weekday()<5 for i in range((date.fromisoformat(first)-start).days))):
                reasons.append('首段从可用日线起点开始')
        if hi>end:
            # A known calendar can confirm the last session even before month-end/weekend.
            known_year=any(s.startswith(hi[:4]) and s>=hi for s in sessions)
            weekdays_left=any((date.fromisoformat(end)+timedelta(days=i)).weekday()<5
                              for i in range(1,(finish-date.fromisoformat(end)).days+1))
            if any(end<s<=hi for s in sessions) or (weekdays_left and not known_year):
                reasons.append('截至所选日期，周期未结束')
        if any(lo<=d<=hi for d in missing):
            reasons.append('周期内有日线缺口')
        if hi>=last and end>last and not sessions and not reasons:
            reasons.append('尾段可用日线截止 '+last)
        aggregate=dict(t=days[-1],period_start=lo,period_end=hi,first_trade_date=days[0],sessions=len(rows),
                       o=number(rows[0]['o']),h=max(number(r['h']) for r in rows),
                       l=min(number(r['l']) for r in rows),c=number(rows[-1]['c']),
                       pc=number(rows[0].get('pc')),v=volume_sum(rows,'v'),a=volume_sum(rows,'a'),
                       partial=bool(reasons),partial_reason='；'.join(reasons),source='daily')
        items.append(aggregate)
        original=source_periods.get((start,finish))
        if original is not None and not reasons:
            if matches(original,aggregate):
                verified.append((aggregate,original))
            else:
                mismatches+=1
    if not mismatches:
        for aggregate,original in verified:
            aggregate.update({k:number(original[k]) for k in ('o','h','l','c','pc','v','a')},source='native')
    return items,0 if mismatches else len(verified),mismatches


async def period_chart(code,day,period,view='latest'):
    period=NAMES.get(period,period)
    interval=INTERVAL[period]
    cutoff=chart_cutoff(day,view)
    end=(date.fromisoformat(cutoff)-timedelta(days=1)).isoformat()
    sessions=await stored_calendar()
    api='market_bj_kline' if code.startswith(('4','8','92')) else 'kline_history'
    full_code=code+'.BJ' if api=='market_bj_kline' else code
    async def retrieve(level):
        try:
            return await asyncio.wait_for(liangmai.call(api,dict(full_code=full_code,interval=level,cq='f',
                et=end.replace('-',''),lt=DAILY_LIMIT),ttl=3600),timeout=9)
        except asyncio.TimeoutError:
            return {}
    daily,native,local=await asyncio.gather(retrieve('d'),retrieve(interval),
                                             asyncio.to_thread(daily_warehouse.read_series,code,cutoff))
    source=records(daily.get('data')) if daily.get('ok') else []
    # A temporary empty or failed history response still allows an explicitly bounded local chart.
    remote_days={d for r in source if (d:=source_date(r.get('t'))) and d<=end}
    local_rows=(local or {}).get('items',[])
    local_days={r['t'] for r in local_rows}
    local_only=not remote_days or max(local_days,default='')>max(remote_days,default='') or remote_days<local_days
    if local_only:
        source=local_rows
    else:
        if not daily.get('_meta',{}).get('cacheHit'):
            def store():
                start=min((d for r in source if (d:=source_date(r.get('t')))),default=end)
                checked=daily_warehouse.inspect(source,sessions,start,end)
                if checked['items'] and not checked['invalid_dates'] and not checked['conflict_dates']:
                    with daily_warehouse.connect() as conn:
                        daily_warehouse.write_snapshot(conn,code,checked['items'],api,
                            daily.get('_meta',{}).get('fetchedAt') or datetime.now(SH).isoformat())
            await asyncio.to_thread(store)
    items,native_count,mismatches=build_periods(source,native.get('data') if native.get('ok') else [],
                                               period,end,sessions)
    partial=[dict(t=r['t'],reason=r['partial_reason']) for r in items if r['partial']]
    return dict(period=period,view=view,signal_date=day,bar_cutoff_exclusive=cutoff,adjustment='前复权',
                source_kind='native_checked' if native_count else 'daily_aggregate',local_only=local_only,
                native_verified=native_count,native_mismatches=mismatches,items=items,count=len(items),
                start=items[0]['first_trade_date'] if items else None,end=items[-1]['t'] if items else None,
                partial_periods=partial,status='ready' if items else 'missing')
