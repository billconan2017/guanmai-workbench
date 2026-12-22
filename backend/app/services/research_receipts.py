"""Read verified business evidence only when its collection contract matches the research query."""
from datetime import datetime
import asyncio
from asyncpg import PostgresError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.liangmai.parsing import records, source_date
from app.services.data_evidence import SH, quote_time
from app.services.market_panels import PANEL_SOURCES, qualified_source, source_params

RANKS={'auction_morning_grab_amount':'1','auction_morning_grab_turnover':'2',
       'auction_morning_grab_open':'3','auction_morning_grab_change':'4'}
PANELS={api:name for name,apis in PANEL_SOURCES.items() for api in apis}
# 无参数、行自带日期的交叉核验收件：空参数才匹配，日期由 qualified_source 逐行核验。
EMPTY_PARAM_RECEIPTS=('trade_daily_tips','sector_csrc_industry','sector_concept_list',
                      'sector_index_list','sector_primary_list')


def contract(api,params,context_day,today):
    wire={k:str(v) for k,v in params.items()}
    explicit=next((source_date(wire[k]) for k in ('tradeDate','trade_date','date') if k in wire),None)
    if explicit and context_day and explicit!=context_day:
        return None
    day=explicit or context_day or today
    if api in RANKS:
        if wire==dict(tradeDate=day,period='0',type=RANKS[api]):
            return day,'auction_rank:'+api
    elif api in PANELS:
        canonical=source_params(api,day,day)
        if canonical is not None and wire=={k:str(v) for k,v in canonical.items()}:
            return day,api
    elif api=='stockpool_limit_down' and wire=={'trade_date':day}:
        return day,api
    elif api=='market_quote' and set(wire)=={'ts_code'}:
        symbol=wire['ts_code']
        if len(symbol)==6 and symbol.isascii() and symbol.isdigit():
            return day,'market_quote:'+symbol
    elif api in EMPTY_PARAM_RECEIPTS and wire=={}:
        return day,api
    return None


def verified(api,payload,day,stamp,params):
    if api in RANKS:
        rows=[r for r in records(payload) if source_date(r.get('time'))==day and str(r.get('period'))=='0'
              and str(r.get('type'))==RANKS[api] and str(r.get('code','')).split('.')[0].isascii() and str(r.get('code','')).split('.')[0].isdigit()
              and len(str(r.get('code','')).split('.')[0])==6]
        return rows or None
    if api=='market_quote':
        code=str(params['ts_code'])
        rows=[r for r in records(payload) if r.get('_quote_api')==api
              and str(r.get('dm') or r.get('code') or '').split('.')[0]==code and source_date(r.get('t'))==day]
        return rows or None
    if api.startswith('stockpool_') and not payload:
        return None
    return qualified_source(api,payload,day,stamp)


def attempt(status,payload,at):
    code=str(payload.get('error_code') or '') if status=='error' and isinstance(payload,dict) else None
    if status=='error':
        if code in ('429','60036'):
            state='local_limited' if payload.get('remote_calls')==0 else 'rate_limited'
        elif code in ('401','403','422'):state='rejected'
        else:state='error'
    else:state=status
    return {'state':state,'code':code,'at':at.isoformat(),'remote_calls':payload.get('remote_calls') if code else None}


async def history(day,key):
    async with engine.connect() as conn:
        # Read the last attempt and the last successful receipts independently. A later
        # throttled call must not erase an earlier valid result or become a zero-row success.
        result=await conn.execute(text("""(SELECT status,payload,fetched_at FROM wb_evidence_history
          WHERE trade_date=:day AND api=:key ORDER BY fetched_at DESC,id DESC LIMIT 1)
          UNION ALL (SELECT status,payload,fetched_at FROM wb_evidence_history
          WHERE trade_date=:day AND api=:key AND status='ready' ORDER BY fetched_at DESC,id DESC LIMIT 3)"""),
          {'day':day,'key':key})
        return list(result.mappings())


async def read(api,params,context_day):
    match=contract(api,params,context_day,datetime.now(SH).date().isoformat())
    if not match:return None
    day,key=match
    last=None
    checked=None
    db_unavailable=False
    try:
        rows=await history(day,key)
    except (SQLAlchemyError,PostgresError,OSError):
        rows=[]
        db_unavailable=True
    for row in rows:
        at=quote_time(row['fetched_at'])
        if at is None or at>datetime.now(SH):
            continue
        if last is None:
            last=attempt(row['status'],row['payload'],at)
        if not checked and row['status']=='ready':
            data=verified(api,row['payload'],day,at,params)
            if data is not None:
                checked=(data,at,'wb_evidence_history')
    if api in PANELS:
        from app.chart_feed.market_snapshots import archive_store
        panel=await asyncio.to_thread(archive_store.read,PANELS[api],day)
        if panel and api in panel.sources:
            payload,stamp=panel.sources[api]
            at=quote_time(stamp)
            early=bool(checked and api.startswith('auction_') and checked[1].date().isoformat()==day and
                       '09:25'<=checked[1].strftime('%H:%M')<'09:30')
            if at and at<=datetime.now(SH) and (not checked or (at>checked[1] and not early)):
                data=verified(api,payload,day,at,params)
                if data is not None:
                    checked=(data,at,'panel_partition')
    return dict(day=day,checked=checked,last_attempt=last,db_unavailable=db_unavailable)
