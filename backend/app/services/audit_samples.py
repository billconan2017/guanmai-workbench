"""Small, private examples from real gateway audits, independent of decision evidence."""
import hashlib
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path

from app.chart_feed.period_store import _replacement
from app.liangmai.contracts import ENDPOINTS,prepare
from app.liangmai.parsing import source_date
from app.services.data_evidence import SH,quote_time
from app.services.interface_audit import response_evidence, DATE_FIELDS, observation_dates, embedded_error

MAX_ROWS=120
MAX_ROW_BYTES=64*1024
KEEP_PER_API=4
SENSITIVE=('token','apikey','password','secret','authorization','cookie','credential','headers')

def root():
    return Path(os.getenv('GUANMAI_AUDIT_SAMPLE_ROOT',Path.home()/'.local/share/guanmai/research/audit_samples'))


def safe(value,token,depth=0):
    if depth>=6:return None
    if isinstance(value,dict):
        return {k:safe(v,token,depth+1) for k,v in list(value.items())[:100] if isinstance(k,str) and (not token or token not in k)
                and not any(word in re.sub('[^a-z0-9]','',k.lower()) for word in SENSITIVE)}
    if isinstance(value,list):
        return [safe(v,token,depth+1) for v in value[:20]]
    if isinstance(value,str):
        if token:value=value.replace(token,'[REDACTED]')
        if re.search(r'(?:[?&](?:token|api[_-]?key|access[_-]?token)=|\bBearer\s+)',value,re.I):
            return '[REDACTED]'
        return value[:2048]
    if isinstance(value,float) and not math.isfinite(value):return None
    if isinstance(value,(int,float,bool)) or value is None:return value
    return None


def normalized(params):
    return {k:str(v) for k,v in sorted(params.items())}


def published_zero(api, params, payload, received_at):
    if api != 'auction_one_word_limit' or not isinstance(payload, dict) or payload.get('todayList') != []:
        return False
    day = source_date(params.get('tradeDate'))
    if not day:
        return False
    from app.services.market_panels import qualified_source
    return qualified_source(api, payload, day, received_at) is not None


def reconcile_sample(value):
    """Interpret a retained receipt without pretending a truncated sample is the entire response."""
    api = value.get('api', '')
    rows = value.get('rows') or []
    payload = value.get('raw_preview')
    issue=embedded_error(payload)
    if issue:
        return {**value,'status':'empty' if issue=='source_resource_missing' else 'error', 'rows':[],
                'total_rows':0,'reported_count':0,'count_kind':'empty','truncated':False,'eligible_day':None,
                'failure_class':issue,'reason':'来源资源不存在（内层404）' if issue=='source_resource_missing' else '来源业务体报告错误'}
    if published_zero(api, value.get('params', {}), payload, value.get('fetched_at')):
        return {**value, 'status':'empty', 'rows':[], 'total_rows':0, 'reported_count':0,
                'count_kind':'records', 'truncated':False, 'verified_zero':True,
                'eligible_day':source_date(value['params']['tradeDate']),
                'auction_counts':{k:payload[k] for k in ('dtCount','zt1Count','zt2Count')}}
    if api == 'auction_one_word_limit' and len(rows)==1 and isinstance(rows[0],dict) and isinstance(rows[0].get('todayList'),list):
        retained=rows[0]['todayList']
        _, kind, stocks=response_evidence(api,rows[0])
        if stocks:
            # Old workers retained at most 20 nested records. Never claim this is the full list.
            clipped=len(retained)>=20
            return {**value, 'rows':stocks,'total_rows':len(stocks),'reported_count':len(stocks),
                    'truncated':clipped,'count_kind':'retained_minimum' if clipped else kind,
                    'verified_list':True,'auction_counts':{k:rows[0][k] for k in ('dtCount','zt1Count','zt2Count') if k in rows[0]}}
    if api.startswith(('market_tick_', 'finance_')) and rows:
        dates = observation_dates(api, rows)
        if dates:
            scope = 'retained_rows' if value.get('truncated') else 'complete_receipt'
            value = {**value,'retained_date_range':{'first':dates[0], 'last':dates[-1],
                        'rows':len(rows), 'scope':scope},
                     'source_date_basis':('披露日' if any(r.get('plrq') for r in rows) else '源业务日期') if api.startswith('finance_') else '成交日'}
            if not value.get('truncated') or api in ('market_tick_today','market_tick_history','market_tick_bj_today') and len(dates)==1:
                value.update(first_date=dates[0],last_date=dates[-1])
    return value


def save(api,params,payload,meta,requested_day,received_at,token=None):
    zero = published_zero(api, params, payload, received_at)
    if api not in ENDPOINTS or (meta.get('status')!='ready' and not (meta.get('status')=='empty' and zero)):return None
    stamp=quote_time(received_at)
    if not stamp:return None
    _,params=prepare(api,params)
    count,kind,flat=response_evidence(api,payload)
    if (not flat or not count) and not zero:return None
    sample=[];size=0
    for row in flat[:MAX_ROWS]:
        limited=safe(row,token)
        length=len(json.dumps(limited,ensure_ascii=False,allow_nan=False).encode())
        if size+length>MAX_ROW_BYTES:
            if not sample and isinstance(limited,dict):
                compact={}
                for k,v in limited.items():
                    part=len(json.dumps({k:v},ensure_ascii=False).encode())
                    if size+part<=MAX_ROW_BYTES:
                        compact[k]=v;size+=part
                if compact:sample.append(compact)
            break
        sample.append(limited);size+=length
    if not sample and not zero:return None
    # The ordinary research path may use this only for a matching request and date.
    explicit=next((d for k in ('date','trade_date','tradeDate','et','endDate') if (d:=source_date(params.get(k)))),None)
    first,last=meta.get('first_date'),meta.get('last_date')
    bound_day=None
    if explicit and (meta.get('date_check')=='contains_requested' or (api.startswith('stockpool_') and not first and not last)):
        bound_day=explicit
    elif not explicit and first==last==stamp.date().isoformat():
        bound_day=first
    symbol=next((str(params[k]).split('.')[0] for k in ('ts_code','full_code','code') if params.get(k)),None)
    if symbol and (api.startswith(('market_quote','market_tick','kline_','factors_')) or api=='market_five'):
        markers={str(v).split('.')[0] for row in flat for k in ('dm','ts_code','full_code','code')
                 if (v:=row.get(k)) and re.fullmatch(r'\d{6}(?:\.[A-Z]{2})?',str(v))}
        if markers and markers!={symbol}:bound_day=None
    if bound_day and bound_day>stamp.date().isoformat():bound_day=None
    params=safe(params,token)
    value=dict(schema_version=2,api=api,source_api=api,params=params,fetched_at=stamp.isoformat(),receipt_at=stamp.isoformat(),
               sample_date=requested_day,observed_day=stamp.date().isoformat(),eligible_day=bound_day,
               first_date=first,last_date=last,total_rows=len(flat),reported_count=count,count_kind=kind,
               rows=sample,truncated=len(flat)>len(sample),receipt_origin='official_audit_sample',status='local',
               cache_hit=True,sample=True,scope='官方接口实测样本，采集日和源数据日期分别展示。')
    preview=safe(payload,token)
    value['raw_preview']=preview if len(json.dumps(preview,ensure_ascii=False).encode())<=MAX_ROW_BYTES else sample[:1]
    value['raw_scope']='脱敏的上游业务体节选；不保存认证参数、请求头或上游消息'
    value=reconcile_sample(value)
    folder=root()/api
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    digest=hashlib.sha256(json.dumps(normalized(params),sort_keys=True).encode()).hexdigest()[:24]
    path=folder/(stamp.date().isoformat()+'-'+digest+'.json')
    with _replacement(path) as stream:
        stream.write(json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode())
    for old in sorted(folder.glob('*.json'),key=lambda p:p.stat().st_mtime_ns,reverse=True)[KEEP_PER_API:]:
        old.unlink(missing_ok=True)
    return dict(rows=len(sample),total_rows=len(flat),received_at=stamp.isoformat())


def read(api,params=None,day=None):
    if api not in ENDPOINTS:return None
    for path in sorted((root()/api).glob('*.json'),key=lambda p:p.stat().st_mtime_ns,reverse=True):
        try:value=json.loads(path.read_bytes())
        except (OSError,ValueError):continue
        if value.get('api')!=api:continue
        value=reconcile_sample(value)
        if not value.get('rows') and not value.get('verified_zero') and not value.get('failure_class'):continue
        if params is not None and (normalized(params)!=normalized(value['params']) or not day or value.get('eligible_day')!=day):
            continue
        if params is not None:
            explicit=next((d for k in ('date','trade_date','tradeDate','et','endDate') if (d:=source_date(params.get(k)))),None)
            # Older audit files can have a source date preceding their observation.
            # Undated calls cannot recreate a point-in-time snapshot for that past day.
            if not explicit and not (value.get('observed_day')==day==value.get('first_date')==value.get('last_date')):
                continue
        if params is not None and value.get('schema_version',1)<2:
            # Samples already retained by an in-flight prior worker have no verified
            # stock-identity/date-set annotation. They remain independently viewable.
            dates={d for row in value['rows'] for key in DATE_FIELDS if (d:=source_date(row.get(key)))}
            symbol=next((str(params[k]).split('.')[0] for k in ('ts_code','full_code','code') if params.get(k)),None)
            wrong_symbol=symbol and any(str(v).split('.')[0]!=symbol for row in value['rows']
                for key in ('dm','ts_code','full_code','code') if (v:=row.get(key)) and re.fullmatch(r'\d{6}(?:\.[A-Z]{2})?',str(v)))
            if (dates and day not in dates) or wrong_symbol or value.get('observed_day','')<day:
                continue
        return value
    return None
