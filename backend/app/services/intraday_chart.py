"""Normalize actual five-minute closes. Never fabricate minute or VWAP values."""
import asyncio
from collections import OrderedDict
from contextlib import nullcontext
from datetime import datetime
from time import monotonic

from app.liangmai.parsing import records,number,snapshot_records,source_date
from app.services.data_evidence import quote_time,SH

def chart_data(day,payload,previous_close=None,now=None):
    now=now or datetime.now(SH)
    bars={}
    for r in records(payload):
        t=quote_time(r.get('t'))
        if not t or t.date().isoformat()!=day or t>now:continue
        hm=t.strftime('%H:%M')
        if not ('09:35'<=hm<='11:30' or '13:05'<=hm<='15:00'):continue
        if t.minute%5 or t.second:continue
        values={k:number(r.get(k)) for k in ('o','h','l','c','v','a','pc')}
        if any(values[k] is None or values[k]<=0 for k in ('o','h','l','c')):continue
        if values['l']>min(values['o'],values['c']) or values['h']<max(values['o'],values['c']):continue
        bars[hm]={'time':hm,'t':t.isoformat(),**values}
    items=[bars[k] for k in sorted(bars)]
    # Minute pc is the previous BAR close in observed payloads, not yesterday's close.
    prior=number(previous_close)
    return {'items':items,'previous_close':prior if prior and prior>0 else None,
            'interval':5,'note':'真实5分钟收盘点与成交量；不是逐笔分时。不插补缺点。成交量单位未经独立核验，暂不绘制VWAP均价线。'}


def previous_close_for(evidence, code, day):
    """Same-session quote yc only; minute pc is never a daily baseline."""
    for key in ('market_quote:'+code, 'market_snapshot_all'):
        item=evidence.get(key,{})
        if item.get('status') not in ('ready','local'):continue
        for row in snapshot_records(item.get('payload')):
            value=number(row.get('yc'))
            if row.get('code')==code and source_date(row.get('t'))==day and value is not None and value>0:
                return value
    return None


def expected_times(day, now):
    """Five-minute end labels for Shanghai's two continuous sessions."""
    if day > now.date().isoformat():
        return []
    cutoff = now.hour*60 + now.minute if day == now.date().isoformat() else 15*60
    return [f'{m//60:02d}:{m%60:02d}' for start,end in ((575,690),(785,900))
            for m in range(start,end+1,5) if m<=cutoff]


async def local_series(code, day, now):
    from sqlalchemy import text
    from app.database import engine
    keys = [prefix+code for prefix in (
        'paper_live_minute:', 'minute_5:', 'paper_morning_minute:', 'intraday_5:', 'chart_intraday_5:')]
    async with engine.connect() as conn:
        params = {'day':day,'keys':keys}
        rows = (await conn.execute(text("""SELECT api,payload,fetched_at FROM wb_evidence
            WHERE trade_date=:day AND api=ANY(:keys) AND status IN ('ready','local')
            ORDER BY fetched_at"""),params)).mappings().all()
        def merge(batches):
            return chart_data(day,[r for batch in batches for r in records(batch['payload'])],now=now)['items']
        items = merge(rows)
        if len(items)<len(expected_times(day,now)):
            # Failed later collections may have replaced a good row in the latest-value table.
            archived = (await conn.execute(text("""SELECT api,payload,max(fetched_at) AS fetched_at
                FROM wb_evidence_history WHERE trade_date=:day AND api=ANY(:keys) AND status IN ('ready','local')
                GROUP BY api,payload ORDER BY fetched_at"""),params)).mappings().all()
            rows = sorted([*archived,*rows],key=lambda row:row['fetched_at'])
            items = merge(rows)
        symbol = (await conn.execute(text("""SELECT status,payload FROM wb_evidence
            WHERE trade_date=:day AND api=:api"""),{'day':day,'api':'market_quote:'+code})).mappings().first()
        prior = previous_close_for({'market_quote:'+code:symbol or {}},code,day)
        if prior is None:
            # Return only this symbol from the full-market snapshot.
            snapshot = (await conn.execute(text("""SELECT CASE jsonb_typeof(payload)
                WHEN 'array' THEN jsonb_path_query_array(payload,
                    '$[*] ? (@.dm == $code || @.code == $code)',jsonb_build_object('code',CAST(:code AS text)))
                ELSE payload END FROM wb_evidence WHERE trade_date=:day AND api='market_snapshot_all'
                    AND status IN ('ready','local')"""),{'day':day,'code':code})).scalar()
            prior = previous_close_for({'market_snapshot_all':dict(status='ready',payload=snapshot)},code,day)
    return items,prior,max((r['fetched_at'] for r in rows),default=None)


# Identical chart requests share the client request and one persistence operation.
# The bounded gates also keep repeated empty responses from consuming provider quota.
_chart_locks = [asyncio.Lock() for _ in range(32)]
_retry_at = OrderedDict()


async def get_chart(code,day,now=None,*,refresh=False):
    from app.services import market_session,workbench as wb
    now = now or datetime.now(SH)
    if day>now.date().isoformat():
        raise ValueError('不能读取未来交易日的走势')
    session = await market_session.status(day,fetch=False)
    expected = expected_times(day,now)
    def result(rows,prior,stamp,status,note):
        seen = {r['time'] for r in rows}
        return dict(items=rows,previous_close=prior,interval=5,source='量脉行情 · 不复权5分钟线',
                    status=status,scope='day',fetched_at=stamp,expected_count=len(expected),
                    missing_times=[hm for hm in expected if hm not in seen],note=note)
    if session['state']=='closed':
        expected = []
        return result([],None,None,'closed','所选日期休市。')
    if not expected:
        return result([],None,None,'pending','等待本交易日第一根5分钟线收盘。')
    async with (_chart_locks[hash((code,day))%len(_chart_locks)] if refresh else nullcontext()):
        rows,prior,stamp = await local_series(code,day,now)
        missing = len(rows)<len(expected)
        if refresh and missing and session['state']=='unknown':
            try:
                session = await asyncio.wait_for(market_session.status(day,fetch=True),timeout=3)
            except asyncio.TimeoutError:
                pass
        if refresh and missing and session['state']=='open':
            end = expected[-1]
            key=(code,day,end)
            if monotonic()>=_retry_at.get(key,0):
                _retry_at[key]=monotonic()+60
                _retry_at.move_to_end(key)
                if len(_retry_at)>512:
                    _retry_at.popitem(last=False)
                compact=day.replace('-','')
                params=dict(full_code=code,interval='5',cq='n',st=compact+'093000',
                            et=compact+end.replace(':','')+'00',lt=60)
                try:
                    raw=await asyncio.wait_for(wb.liangmai.call('kline_history',params,ttl=120),timeout=7)
                except asyncio.TimeoutError:
                    # The shared client can still cache its in-flight response for the next read.
                    raw={}
                valid=chart_data(day,raw.get('data') if raw.get('ok') else [],now=now)['items']
                if valid:
                    rows=chart_data(day,[*rows,*valid],now=now)['items']
                    # A chart backfill is never a contemporaneous paper-account observation.
                    await wb.save_evidence('chart_intraday_5:'+code,day,{'ok':True,'data':rows})
                    stamp=datetime.now(SH)
        if len(rows)==len(expected):
            return result(rows,prior,stamp,'ready','已核对截至当前交易时段的5分钟收盘点。')
        if session['state']=='unknown':
            return result(rows,prior,stamp,'calendar_unknown','交易日历待核验，展示已有记录。')
        if session['state']=='closed':
            expected=[]
            return result([],None,None,'closed','所选日期休市。')
        return result(rows,prior,stamp,'partial' if rows else 'missing',
                      '部分5分钟线仍缺失，保留行情断点。' if rows else '量脉尚未返回该交易日的有效5分钟线。')


async def observed_quotes(code,day,now):
    """Only quotes recorded locally, ordered by provider time within this Shanghai day."""
    from datetime import timedelta
    from sqlalchemy import text
    from app.database import engine
    start=datetime.fromisoformat(day).replace(tzinfo=SH)
    async with engine.connect() as conn:
        rows=(await conn.execute(text("""SELECT quote_at,price FROM wb_quote_observations
            WHERE code=:code AND quote_at>=:start AND quote_at<:end
              AND quote_at<=:now AND observed_at<=:now AND trade_date=:day AND price>0
            ORDER BY quote_at"""),dict(code=code,day=start.date(),start=start,
                                       end=start+timedelta(days=1),now=now))).mappings()
        return [dict(time=r['quote_at'].astimezone(SH).strftime('%H:%M:%S'),price=float(r['price'])) for r in rows]


async def chart_with_observations(code,day,*,refresh=False):
    now=datetime.now(SH)
    if day>now.date().isoformat():
        raise ValueError('不能读取未来交易日的走势')
    chart,quotes=await asyncio.gather(get_chart(code,day,now,refresh=refresh),observed_quotes(code,day,now))
    return {**chart,'observed_quotes':quotes,'observed_quotes_scope':'selected_session',
            'observed_quotes_source':'本地留存的量脉报价，时间为行情源时间'}
