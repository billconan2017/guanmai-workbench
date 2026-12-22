"""Unadjusted exchange-session bars and explicitly unfinished intraday candles."""
import asyncio
from datetime import date, datetime, time
from time import monotonic

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number, records, source_date
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar


REMOTE_BUDGET = 6.0


async def optional_request(coroutine, deadline, default):
    """The shared client coalesces in-flight requests and can cache a late response."""
    remaining = REMOTE_BUDGET if deadline is None else max(0,deadline-monotonic())
    try:
        return await asyncio.wait_for(coroutine,remaining)
    except asyncio.TimeoutError:
        return default


def kline_market(code):
    # The current BSE equity namespace is 920xxx. Do not route 900xxx Shanghai B shares here.
    return ('market_bj_kline',code+'.BJ') if code.startswith('920') else ('kline_history',code)


def labels(start,end):
    return [f'{m//60:02d}:{m%60:02d}' for m in range(start,end+1,5)]


HOURS = (labels(575,630),labels(635,690),labels(785,840),labels(845,900))
FIVE = tuple(hm for group in HOURS for hm in group)
SIXTY = tuple(group[-1] for group in HOURS)
FIELDS = ('o','h','l','c','v','a','pc')


def read_bars(rows, allowed, interval, end):
    output={}
    for row in records(rows):
        stamp=quote_time(row.get('t'))
        if not stamp or stamp>end or stamp.second or stamp.microsecond or stamp.date().isoformat() not in allowed:
            continue
        if stamp.strftime('%H:%M') not in (FIVE if interval==5 else SIXTY) or number(row.get('sf'))==1:
            continue
        vals={k:number(row.get(k)) for k in FIELDS}
        if any(vals[k] is None or vals[k]<=0 for k in ('o','h','l','c')):
            continue
        if not vals['l'] <= min(vals['o'],vals['c']) <= max(vals['o'],vals['c']) <= vals['h']:
            continue
        if any(vals[k] is not None and vals[k]<0 for k in ('v','a')):
            continue
        key=stamp.strftime('%Y-%m-%d %H:%M:%S')
        output[key]=dict(t=key,**vals,complete=True,source=f'量脉原生{interval}分钟')
        api=row.get('source_api')
        if api:
            output[key]['source_api']=api
        if row.get('source'):
            output[key]['source']=row['source']
        elif api and api not in ('market_bj_kline','kline_history','kline_vip_history'):
            output[key]['source']=api
        if row.get('volume_basis'):
            output[key]['volume_basis']=row['volume_basis']
    return output


def aggregate(parts,source):
    def total(k):
        return sum(row[k] for row in parts) if all(row[k] is not None for row in parts) else None
    bases={p.get('volume_basis','native_provider') for p in parts}
    compatible=len(bases)==1
    return dict(t=parts[-1]['t'],o=parts[0]['o'],h=max(row['h'] for row in parts),
                l=min(row['l'] for row in parts),c=parts[-1]['c'],pc=parts[0]['pc'],
                v=total('v') if compatible else None,a=total('a') if compatible else None,complete=True,source=source,
                volume_basis=next(iter(bases)) if compatible else 'mixed_unverified',
                input_sources=sorted({s for p in parts for s in (p.get('input_sources') or
                                     [p.get('source_api') or p.get('source')]) if s}))


def build(days,interval,end,five,hourly):
    items=[];gaps=[];forming=None;pending_gaps=[]
    cutoff=end.strftime('%Y-%m-%d %H:%M:%S')
    for day in days:
        def key(hm):
            return day+' '+hm+':00'
        if interval==5:
            for hm in FIVE:
                stamp=key(hm)
                if stamp<=cutoff:
                    if stamp in five:items.append(five[stamp])
                    else:gaps.append(stamp)
            continue
        day_parts=[];missing_hours=[];partial_hour=None
        for group in HOURS:
            finish=key(group[-1])
            if finish<=cutoff and finish in hourly:
                day_parts.append(hourly[finish]);continue
            due=[key(hm) for hm in group if key(hm)<=cutoff]
            if not due:continue
            missing=[t for t in due if t not in five]
            if finish<=cutoff:
                if missing:missing_hours.append(finish)
                else:day_parts.append(aggregate([five[t] for t in due],'12根5分钟线合成'))
            elif missing:
                pending_gaps.extend(missing)
            else:
                partial_hour=aggregate([five[t] for t in due],'已结束5分钟线合成')
                partial_hour.update(complete=False,asof=due[-1],scheduled_end=finish)
        if interval==60:
            items.extend(day_parts);gaps.extend(missing_hours)
            if partial_hour:forming=partial_hour
        else:
            finish=key('15:00')
            if finish<=cutoff:
                if len(day_parts)==4:items.append(aggregate(day_parts,'4根60分钟线合成'))
                else:gaps.append(finish)
            elif not missing_hours and not pending_gaps and (day_parts or partial_hour):
                parts=day_parts+([partial_hour] if partial_hour else [])
                forming=aggregate(parts,'已结束小时线及5分钟线合成')
                forming.update(complete=False,asof=parts[-1]['t'],scheduled_end=finish)
            elif missing_hours:pending_gaps.extend(missing_hours)
    has_data=bool(items or forming)
    if gaps or pending_gaps:
        status='partial' if has_data else 'missing'
    else:
        status='ready' if has_data else 'pending'
    return dict(items=items,forming=forming,missing_times=gaps,forming_missing_times=pending_gaps,
                expected_count=len(items)+len(gaps),status=status)


async def cached(day_list,code,interval,end):
    keys=[f'chart_native_{interval}:{code}']
    api,_=kline_market(code)
    if interval==5 and api!='market_bj_kline':
        keys.extend(prefix+code for prefix in ('minute_5:','intraday_5:','paper_morning_minute:',
                                                'paper_live_minute:','chart_intraday_5:'))
    async with engine.connect() as c:
        rows=(await c.execute(text("""SELECT payload FROM wb_evidence
            WHERE trade_date=ANY(:days) AND api=ANY(:keys) AND status IN ('ready','local')
            ORDER BY fetched_at"""),dict(days=day_list,keys=keys))).scalars().all()
    bars={}
    for payload in rows:
        if api=='market_bj_kline':
            payload=[r for r in records(payload) if r.get('source_api')==api]
        bars.update(read_bars(payload,day_list,interval,end))
    return bars


async def supplement(code,interval,days,end,bars,deadline=None):
    from app.services import workbench as wb
    dates=sorted(days)
    if not dates:return
    expected=FIVE if interval==5 else SIXTY
    cutoff=min(end,datetime.combine(date.fromisoformat(dates[-1]),time(15),SH))
    compact=lambda d:d.replace('-','')
    api,full_code=kline_market(code)
    response=await optional_request(wb.liangmai.call(api,dict(full_code=full_code,interval=str(interval),
        cq='n',st=compact(dates[0])+'093000',et=cutoff.strftime('%Y%m%d%H%M%S'),
        lt=480 if interval==5 else 40),ttl=40 if cutoff.date()==datetime.now(SH).date() else 3600),deadline,{})
    if not response.get('ok'):return
    new=read_bars(response.get('data'),set(dates),interval,end)
    for row in new.values():row['source_api']=api
    bars.update(new)
    for day in dates:
        day_rows=[bars.get(day+' '+hm+':00') for hm in expected]
        if all(day_rows) and any(row['t'] in new for row in day_rows):
            # Persist complete sets only, so replay cutoffs cannot truncate a cached day.
            await wb.save_evidence(f'chart_native_{interval}:{code}',day,dict(ok=True,data=day_rows))


async def session_days(day,count,deadline=None):
    from app.services import workbench as wb
    calendar=set(await stored_calendar())
    selected=[]
    year=int(day[:4])
    for target_year in (year,year-1):
        prefix=str(target_year)
        available={d for d in calendar if d[:4]==prefix}
        if not available:
            result=await optional_request(wb.liangmai.call('basic_trade_calendar',{'year':prefix},ttl=3600),deadline,{})
            available={d for value in result.get('data') or [] if (d:=source_date(value)) and d[:4]==prefix} if result.get('ok') else set()
            if not available:break
            key='basic_trade_calendar' if target_year==year else 'calendar_previous_year'
            await wb.save_evidence(key,day,result)
        selected.extend(d for d in available if d<=day)
        if len(selected)>=count:break
    return sorted(selected)[-count:]


async def history_bars(code,day,interval=60,sessions=5,cutoff=None):
    if not(code.isdigit() and len(code)==6 and interval in (5,60,240) and 1<=sessions<=10):
        raise ValueError('股票代码、交易日数或K线周期无效')
    now=datetime.now(SH)
    if day>now.date().isoformat():raise ValueError('不能读取未来行情')
    end=min(now,datetime.combine(date.fromisoformat(day),time(15),SH))
    if cutoff is not None:
        stamp=quote_time(cutoff)
        if not stamp or stamp.date().isoformat()!=day:raise ValueError('回放截止时间需与查询日期一致')
        end=min(stamp,end)
    deadline=monotonic()+REMOTE_BUDGET
    days=await session_days(day,sessions,deadline)
    meta=dict(code=code,interval=interval,trade_days=days,cutoff=end.isoformat(),adjustment='n',
              note='5分钟与60分钟按交易时段收盘，4小时按一个A股交易日合成。成交量、成交额沿用源单位。')
    if not days:return {**meta,**build([],interval,end,{},{}),'status':'calendar_unknown'}
    cutoff_text=end.strftime('%Y-%m-%d %H:%M:%S')
    hours={}
    if interval==5:
        five=await cached(days,code,5,end)
    else:
        five,hours=await asyncio.gather(cached(days,code,5,end),cached(days,code,60,end))
        need={d for d in days for group in HOURS if (finish:=d+' '+group[-1]+':00') <= cutoff_text
              and finish not in hours and not all(d+' '+hm+':00' in five for hm in group)}
        await supplement(code,60,need,end,hours,deadline)
    missing={d for d in days for group in HOURS if interval==5 or d+' '+group[-1]+':00' not in hours
             for hm in group if (stamp:=d+' '+hm+':00') <= cutoff_text and stamp not in five}
    await supplement(code,5,missing,end,five,deadline)
    return {**meta,**build(days,interval,end,five,hours)}
