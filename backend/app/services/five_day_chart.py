"""Unadjusted minute charts on the exchange calendar, with independently checked volume units."""
import asyncio
from calendar import monthrange
from contextlib import asynccontextmanager
from collections import OrderedDict
from datetime import date, datetime, timedelta
import re
from time import monotonic

import httpx
from sqlalchemy import text

from app.market_hours import time_grid
from app.liangmai.bar_units import verified_lots
from app.database import engine
from app.liangmai.client import liangmai
from app.liangmai.parsing import number, records, source_date
from app.services.data_evidence import quote_time, SH
from app.services.hour_chart import REMOTE_BUDGET, cached as native_cache, kline_market, optional_request
from app.services.intraday_chart import local_series
from app.services.market_session import stored_calendar
from app.services.workbench import save_evidence

INTERACTIVE_WARM_BUDGET = 1.5
_refreshing_codes: set[str] = set()
_attempts = OrderedDict()


_monthly_calendars = OrderedDict()


def exchange_flags(payload, month):
    """Require an explicit exchange status for every civil date in the requested month."""
    flags = {}
    for row in records(payload):
        day = row.get('jyrq')
        flag = str(row.get('jybz'))
        if not isinstance(day,str) or not day.startswith(month+'-') or flag not in ('0','1') or day in flags:
            return None
        flags[day] = (flag=='1')
    year,number_month = map(int,month.split('-'))
    expected = {f'{month}-{d:02d}' for d in range(1,monthrange(year,number_month)[1]+1)}
    if flags.keys()!=expected or any(v and date.fromisoformat(d).weekday()>=5 for d,v in flags.items()):
        return None
    return flags


@asynccontextmanager
async def refresh_slot(code):
    # On one event loop the claim is atomic until the first await.
    # A busy symbol must not suppress a different symbol in the same collection round.
    if code in _refreshing_codes:
        yield False
        return
    _refreshing_codes.add(code)
    try:
        yield True
    finally:
        _refreshing_codes.discard(code)


async def exchange_month(month):
    now=monotonic()
    if month in _monthly_calendars and _monthly_calendars[month][0]>now:
        return _monthly_calendars[month][1]
    flags=None
    try:
        async with httpx.AsyncClient(timeout=3,trust_env=False,follow_redirects=False) as client:
            response=await client.get('https://www.szse.cn/api/report/exchange/onepersistenthour/monthList',
                                      params={'month':month})
            response.raise_for_status()
            doc=response.json()
            flags=exchange_flags(doc.get('data'),month) if isinstance(doc,dict) else None
    except (httpx.HTTPError,ValueError):
        pass
    _monthly_calendars[month]=(now+(86400 if flags else 30),flags)
    _monthly_calendars.move_to_end(month)
    if len(_monthly_calendars)>48:
        _monthly_calendars.popitem(last=False)
    return flags


async def chart_sessions(day,count,deadline=None):
    target=date.fromisoformat(day)
    if count==1 and target.weekday()>=5:
        return 'closed',[],None,True
    local=sorted({d for x in await stored_calendar() if (d:=source_date(x)) and date.fromisoformat(d).weekday()<5})
    sessions=[]
    state=None
    cutoff=target
    covered=False
    # Fetch the prior month (including the prior calendar year) when the requested window crosses it.
    for _ in range(3):
        month=cutoff.strftime('%Y-%m')
        year=cutoff.strftime('%Y')
        year_days=[d for d in local if d.startswith(year+'-')]
        full_local_year=len({d[5:7] for d in year_days})==12
        if full_local_year and year_days[0][:7]<=month<=year_days[-1][:7]:
            month_days=[d for d in year_days if d.startswith(month+'-') and d<=cutoff.isoformat()]
            # The first/last missing weekdays might be outside local coverage.
            bounded=year_days[0]<=cutoff.isoformat()<=year_days[-1]
            if cutoff<target and month==year_days[-1][:7] and year_days[-1]!=cutoff.isoformat():
                bounded=False
        else:
            bounded=False
        if not bounded:
            flags=await optional_request(exchange_month(month),deadline,None)
            if flags is None:
                if state is None:
                    state='closed' if target.weekday()>=5 else 'open' if day in local else 'unknown'
                    if state=='open':sessions=[day]
                break
            month_days=sorted(d for d,is_open in flags.items() if is_open and d<=cutoff.isoformat())
        if state is None:
            state='open' if day in month_days else 'closed'
            if state=='closed' and count==1:
                return state,[],None,True
        sessions=month_days+sessions
        if len(sessions)>=count+1:
            covered=True
            break
        cutoff=cutoff.replace(day=1)-timedelta(days=1)
    days=sessions[-count:]
    previous=sessions[-count-1] if len(sessions)>count else None
    return state or 'unknown',days,previous,covered or len(days)==count


def bars_by_day(rows,days,interval,now):
    expected = set(time_grid(interval))
    out = {day:{} for day in days}
    for row in records(rows):
        stamp = quote_time(row.get('t'))
        if not stamp or stamp > now or stamp.second or stamp.microsecond:
            continue
        day,hm = stamp.date().isoformat(),stamp.strftime('%H:%M')
        if day not in out or hm not in expected or number(row.get('sf'))==1:
            continue
        o,h,l,c = (number(row.get(k)) for k in ('o','h','l','c'))
        if None in (o,h,l,c) or not 0<l<=min(o,c)<=max(o,c)<=h:
            continue
        out[day][hm] = dict(t=stamp.isoformat(),time=hm,o=o,h=h,l=l,c=c,
                            v=number(row.get('v')),a=number(row.get('a')),pc=number(row.get('pc')))
        out[day][hm].update({key:row[key] for key in (
            'turnover_evidence','turnover_received_at','reported_lots','candidate_shares') if key in row})
        if source:=row.get('source_api') or row.get('source'):
            out[day][hm]['source']=source
    return out


def session_rows(day,by_time,interval,now,prior,prior_source):
    expected = time_grid(interval)
    through = now.strftime('%H:%M') if day==now.date().isoformat() else '15:00'
    elapsed = [hm for hm in expected if hm<=through]
    rows = [by_time[hm] for hm in elapsed if hm in by_time]
    lots = verified_lots(rows)
    # A snapshot counter difference carries its own row-level scale check and is
    # already expressed in lots. It may sit beside native bars, so it is shown per
    # row; it never feeds the session average price, which needs complete candles.
    sampled = lambda bar: bar.get('volume_basis') == 'sampled_counter_lots'
    checked = lambda bar: bar.get('turnover_evidence') in ('bucket','day','zero_pair') or bar.get('source')=='liangmai_rechecked'
    display_lots = lots or any(sampled(bar) or checked(bar) for bar in rows)
    continuous = lots
    volume = amount = 0
    items = []
    for hm in elapsed:
        if hm not in by_time:
            continuous=False
            continue
        bar=by_time[hm]
        v,a = bar['v'],bar['a']
        if v is None or a is None or v<0 or a<0 or (v==0)!=(a==0):
            continuous=False
        if sampled(bar) or bar.get('price_kind') == 'sampled_quote' or bar.get('o') is None:
            continuous=False
        if continuous:
            volume+=v
            amount+=a
        items.append(dict(**{k:bar[k] for k in ('t','time','o','h','l','c')},
                          a=a if a is not None and a>=0 else None,
                          v=v if (lots or sampled(bar) or checked(bar)) and v is not None and v>=0 else None,
                          **({key:bar[key] for key in ('volume_basis','price_kind','turnover_evidence','turnover_received_at','reported_lots','candidate_shares') if key in bar}),
                          avg_price=round(amount/(100*volume),4) if continuous and volume else None,
                          pct=round((bar['c']/prior-1)*100,4) if prior else None))
    # 09:30 是集合竞价分钟（连续竞价从 09:31 起），上游 1m 只给少数标的这一根。
    # 只缺它不算缺口，否则每只股票都标 partial。
    missing = [hm for hm in elapsed if hm not in by_time and not (interval==1 and hm=='09:30')]
    return dict(day=day,items=items,previous_close=prior,previous_close_source=prior_source,
                interval=interval,volume_unit='手' if display_lots else None,amount_unit='元' if display_lots else None,
                source='kline_vip_history' if interval==1 else 'kline_history',
                expected_times=expected,available_through=elapsed[-1] if elapsed else None,
                missing_times=missing,status=('partial' if missing else 'ready') if items else 'missing')


async def cached(code,days):
    async with engine.connect() as conn:
        minute = (await conn.execute(text("""SELECT trade_date,payload FROM wb_evidence
            WHERE trade_date=ANY(:days) AND api=:api AND status='ready'"""),
            dict(days=days,api='chart_intraday_1:'+code))).all()
        # Prefer the first valid same-day symbol quote. A daily bar's pc is also a session baseline.
        local = (await conn.execute(text("""SELECT DISTINCT ON(trade_date) trade_date,prev_close
            FROM wb_quote_observations WHERE code=:code AND trade_date=ANY(:days)
            ORDER BY trade_date,quote_at"""),dict(code=code,days=[date.fromisoformat(d) for d in days]))).all()
        spot={d.isoformat():float(p) for d,p in local}
        missing=[d for d in days if d not in spot]
        if missing:
            snapshots=(await conn.execute(text("""SELECT trade_date,jsonb_path_query_first(
                payload,'$[*] ? (@.dm == $code || @.code == $code)',jsonb_build_object('code',CAST(:code AS text)))
                FROM wb_evidence WHERE trade_date=ANY(:days) AND api IN ('market_snapshot_all',:api)
                AND status IN ('ready','local') ORDER BY fetched_at DESC"""),
                dict(code=code,days=missing,api='market_quote:'+code))).all()
            for d,row in snapshots:
                if row and source_date(row.get('t'))==d and (number(row.get('yc')) or 0)>0:
                    spot.setdefault(d,number(row['yc']))
    return {d:p for d,p in minute},spot


async def request(api,code,interval,start,end,limit,ttl,sessions=None):
    if '.' not in code:
        from app.services.quote_calibrate import full_symbol
        code = full_symbol(code)
    if interval=='1' and isinstance(sessions,dict):
        from app.liangmai.minute_windows import fetch_missing_minutes
        async def publish(day, rows):
            await asyncio.to_thread(_publish_minute_window,code.split('.')[0],day,rows)
        # Earlier successful chunks survive a later timeout or worker restart.
        cached_rows, missing = await asyncio.to_thread(_known_minute_windows,code.split('.')[0],sessions)
        new_rows = await fetch_missing_minutes(liangmai.call,code,missing,end,ttl,publish=publish)
        return cached_rows + new_rows
    if interval=='1' and sessions:
        from app.liangmai.minute_windows import fetch_minutes
        return await fetch_minutes(liangmai.call,code,sessions,end,ttl)
    response = await liangmai.call(api,dict(full_code=code,interval=interval,cq='n',st=start,et=end,lt=limit),ttl=ttl)
    return records(response.get('data')) if response.get('ok') else []


def _known_minute_windows(code,sessions):
    from app.chart_feed.store import ParquetStore
    store = ParquetStore()
    known, missing = [], {}
    for day,wanted in sessions.items():
        remaining = set(wanted)
        for row in store.read_frequency(code,day,'1m'):
            hm = row['time'][11:16]
            if hm not in remaining or row['source']!='kline_vip_history':
                continue
            remaining.remove(hm)
            known.append(dict(t=row['time'],o=row['open'],h=row['high'],l=row['low'],c=row['close'],
                              a=row['amount_yuan'],v=row['volume_lots']))
        if remaining:
            missing[day] = remaining
    return known, missing


def _publish_minute_window(code,day,rows):
    from app.chart_feed.liangmai_mapping import normalize_liangmai_session
    from app.chart_feed.store import ParquetStore
    now = datetime.now(SH)
    bars = bars_by_day(rows,[day],1,now)[day]
    if not bars:
        return
    session = session_rows(day,bars,1,now,None,None)
    batch = normalize_liangmai_session(code,day,{'days':[session]},now=now)
    ParquetStore().upsert(batch,missing_only=True)


def improves_coverage(native, five_labels):
    # A completed 5-minute bar spans five source minutes; the opening bar also covers 09:30.
    # Prefer minute detail on a tie and when less than a complete 5-minute bar is missing.
    represented=sum(6 if hm=='09:35' else 5 for hm in five_labels)
    return represented>0 and (not native or represented-len(native)>=5)


async def stored_five(code,days,now):
    api,full_code=kline_market(code)
    if api=='market_bj_kline':
        saved=await native_cache(days,code,5,now)
        bars=bars_by_day(list(saved.values()),days,5,now)
        prior={d:None for d in days}
    else:
        local=await asyncio.gather(*(local_series(code,d,now) for d in days))
        bars={d:bars_by_day(rows,[d],5,now)[d] for d,(rows,_,_) in zip(days,local)}
        prior={d:base for d,(_,base,_) in zip(days,local)}
    return bars,prior


async def fallback_days(code,days,now,deadline=None,existing=None,*,gateway_budget=False):
    """Reuse the archive first; one range request covers any missing 5-minute sessions."""
    api,full_code=kline_market(code)
    bars,prior=existing if existing is not None else await stored_five(code,days,now)
    missing = [d for d in days if any(hm not in bars[d] for hm in time_grid(5)
               if d < now.date().isoformat() or hm <= now.strftime('%H:%M'))]
    if missing:
        end = now.strftime('%H%M') if missing[-1]==now.date().isoformat() else '1500'
        pull = request(api,full_code,'5',missing[0].replace('-','')+'093000',
                       missing[-1].replace('-','')+end+'00',48*len(days),60)
        raw = await pull if gateway_budget else await optional_request(pull,deadline,[])
        fresh = bars_by_day(raw,missing,5,now)
        for d in missing:
            if fresh[d]:
                bars[d].update(fresh[d])
                prefix='chart_native_5:' if api=='market_bj_kline' else 'chart_intraday_5:'
                payload=[dict(row,source_api=api) for row in bars[d].values()]
                await save_evidence(prefix+code,d,dict(ok=True,data=payload))
    return bars,prior


def baseline(day,previous,spot,daily,minutes):
    daily_pc = number(daily.get(day,{}).get('pc'))
    opening = minutes.get('09:30',{})
    open_pc = number(opening.get('pc'))
    sources=[(price,label) for price,label in [(spot,'同日个股报价'),(daily_pc,'同日不复权日线')]
             if price and price>0]
    if sources:
        if any(abs(p-sources[0][0])>.005 for p,_ in sources):
            return None,'同日昨收来源冲突'
        return sources[0]
    prior_close = number(daily.get(previous,{}).get('c'))
    if open_pc and open_pc>0 and prior_close and abs(prior_close-open_pc)<.005:
        return open_pc,'开盘分钟前收与前一交易日收盘一致'
    return None,None


async def load_chart(code,day,count=5,*,background=False):
    now=datetime.now(SH)
    if (not re.fullmatch(r'[0-9]{6}',code) or count not in (1,5)
            or date.fromisoformat(day)>now.date()):
        raise ValueError('代码、日期或交易日数量无效')
    deadline=monotonic()+REMOTE_BUDGET
    state,days,previous,complete=await chart_sessions(day,count,deadline)
    status=('calendar_unknown' if state=='unknown' else 'closed' if state=='closed' and count==1
            else 'ready' if complete else 'calendar_incomplete')
    result=dict(code=code,day=day,days=[],anchor_close=None,requested_session=state,status=status,
                through_day=days[-1] if days else None)
    if not days:
        return result
    prevs=dict(zip(days,[previous,*days[:-1]]))
    async with refresh_slot(code) as can_refresh:
        if not can_refresh:deadline=monotonic()
        raw_local,spot=await cached(code,days)
        api,full_code=kline_market(code)
        if api=='market_bj_kline':raw_local={}
        minute=bars_by_day([r for payload in raw_local.values() for r in records(payload)],days,1,now)
        through=now.strftime('%H:%M')
        elapsed={d:[hm for hm in time_grid(1) if d<now.date().isoformat() or hm<=through] for d in days}
        missing=[d for d in days if any(hm not in minute[d] for hm in elapsed[d])]
        sparse=[d for d in missing if not minute[d] or improves_coverage(
            minute[d],(hm for hm in time_grid(5) if d<now.date().isoformat() or hm<=through))]
        stored=await stored_five(code,sparse,now) if sparse else ({},{})
        for d,base in stored[1].items():
            if base:spot.setdefault(d,base)
        warm=all(not elapsed[d] or max(len(minute[d]),5*len(stored[0].get(d,{}))) >= .9*len(elapsed[d]) for d in days)
        today=now.date().isoformat()
        live_gap=today in missing
        if live_gap and api=='market_bj_kline':
            live_gap=any(hm<=through and hm not in stored[0].get(today,{}) for hm in time_grid(5))
        # The collection worker can finish a selected historical session or the
        # morning during lunch. A short foreground deadline would discard it.
        gateway_budget = can_refresh and background and bool(missing)
        if warm and not (background and live_gap):
            deadline=min(deadline,monotonic()+INTERACTIVE_WARM_BUDGET)
        minute_task = None
        if can_refresh and missing and api!='market_bj_kline':
            key=(code,tuple(missing))
            if monotonic() >= _attempts.get(key,0):
                _attempts[key]=monotonic()+30
                _attempts.move_to_end(key)
                if len(_attempts)>512:
                    _attempts.popitem(last=False)
                end_hm=now.strftime('%H%M') if missing[-1]==now.date().isoformat() else '1500'
                wanted = {d:set(elapsed[d])-minute[d].keys() for d in missing} if background else missing
                pull=request('kline_vip_history',full_code,'1',missing[0].replace('-','')+'093000',
                             missing[-1].replace('-','')+end_hm+'00',60,30,wanted)
                minute_task=pull if gateway_budget else optional_request(pull,deadline,[])
        start=(prevs[days[0]] or days[0]).replace('-','')
        jobs={}
        if any(not spot.get(d) for d in days):
            jobs['daily']=optional_request(request(api,full_code,'d',start,days[-1].replace('-',''),count+1,3600),deadline,[])
        if minute_task:jobs['minute']=minute_task
        fetched_data=dict(zip(jobs,await asyncio.gather(*jobs.values())))
        if minute_task:
            raw=fetched_data['minute']
            fetched=bars_by_day(raw,days,1,now)
            for d in missing:
                if fetched[d]:
                    minute[d].update(fetched[d])
                    payload=[minute[d][hm] for hm in sorted(minute[d])]
                    if payload!=raw_local.get(d):
                        await save_evidence('chart_intraday_1:'+code,d,dict(ok=True,data=payload))
        daily={source_date(r.get('t')):r for r in fetched_data.get('daily',[])}
        fallback=[d for d in sparse if not minute[d] or improves_coverage(
            minute[d],(hm for hm in time_grid(5) if d<now.date().isoformat() or hm<=through))]
        five,local_prior=({},{})
        if fallback:
            five,local_prior=await fallback_days(code,fallback,now,deadline,stored,
                                                 gateway_budget=gateway_budget and api=='market_bj_kline')
        for d in days:
            bars=minute[d]
            prior,label=baseline(d,prevs[d],spot.get(d),daily,bars)
            interval=1
            if not bars or (d in five and improves_coverage(bars,five[d])):
                bars=five.get(d,{})
                interval=5
                if not prior and not label:
                    prior=local_prior.get(d)
                    label='同日个股报价' if prior else None
                if not prior and not label and '09:35' in bars:
                    first_pc=number(bars['09:35'].get('pc'))
                    last_close=number(daily.get(prevs[d],{}).get('c'))
                    if first_pc and first_pc>0 and last_close and abs(first_pc-last_close)<.005:
                        prior,label=first_pc,'首根5分钟前收与前一交易日收盘一致'
            entry=session_rows(d,bars,interval,now,prior,label)
            if interval==5:entry['source']=api
            result['days'].append(entry)
    if result['status']=='ready' and any(d['status']!='ready' for d in result['days']):
        if any(d['items'] for d in result['days']):
            result['status']='partial'
        else:
            result['status']='missing' if any(d['available_through'] for d in result['days']) else 'pending'
    result['anchor_close']=result['days'][0]['previous_close']
    return result
