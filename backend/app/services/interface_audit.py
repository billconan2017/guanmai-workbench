"""Metadata-only capability evidence; successful calls are not trading readiness."""
from collections import Counter
from functools import lru_cache
import json
import math
from pathlib import Path
from app.liangmai.parsing import records, dragon_records, snapshot_records, source_date
from app.services.data_evidence import freshness
from app.services.data_evidence import quote_time

DATE_FIELDS = ('t', 'time', 'trade_date', 'tradeDate', 'date', 'date1', 'endDate')
ANOMALY_HISTORY = {'anomaly_all_history', 'anomaly_stock_history'}

# Only unambiguous wrapper metadata is ignored. Numeric zero is valid business data.
METADATA={'page','pageNo','pageNum','pageSize','total','totalCount','count','hasNext','hasMore','nextCursor',
          'pageInfo','pagination','metadata','meta','colNameList','columns','t','time','date','trade_date',
          'tradeDate','endDate','date1','dateId','update_time','report_period','calc_version'}
SECRET={'token','apikey','api_key','secret','password','authorization'}
COLLECTIONS=('items','list','rows','records','todayList','datas','dataList','resultList','data','contentList')
FACTOR_META={'code','name','theme','trade_date','update_time','report_period','calc_version'}


def has_content(value):
    if isinstance(value,dict):
        return any(has_content(v) for k,v in value.items() if k not in METADATA and str(k).lower() not in SECRET)
    if isinstance(value,(list,tuple)):
        return any(has_content(v) for v in value)
    if isinstance(value,str):
        return bool(value.strip())
    if isinstance(value,float):
        return math.isfinite(value)
    return value is not None


@lru_cache(maxsize=1)
def factor_columns():
    catalog=json.loads((Path(__file__).resolve().parents[1]/'liangmai/research_catalog.json').read_text())['endpoints']
    return {api:set(meta['fields'])-FACTOR_META for api,meta in catalog.items() if api.startswith('factors_')}


def embedded_error(data):
    """Some gateway successes carry only a vendor resource error inside data."""
    if isinstance(data,dict) and set(data)=={'error'} and data.get('error'):
        return 'source_resource_missing' if str(data['error']).lstrip().startswith('404:') else 'source_error'
    return None


def response_evidence(api,data):
    """Return a count, its meaning and display rows. Metadata cannot witness a result."""
    if embedded_error(data):return 0,'empty',[]
    if api=='basic_trade_calendar' and isinstance(data,list):
        dates={d:value for value in data if (d:=source_date(value))}
        rows=[{'value':v} for _,v in sorted(dates.items())]
        return len(rows),'records',rows
    if api=='auction_one_word_limit' and isinstance(data,dict) and isinstance(data.get('todayList'),list):
        rows=[r for r in data['todayList'] if isinstance(r,dict) and any(r.get(k) for k in ('dm','gpdm','code','thsCode','ts_code'))]
        return len(rows),'records',rows
    if api=='lhb_daily':
        rows=dragon_records(data)
        return len(rows),'records',rows
    if api=='sector_detail_list' and isinstance(data,dict):
        members=data.get('stocks')
        rows=[r for r in members if isinstance(r,dict) and (r.get('dm') or r.get('code'))] if isinstance(members,list) else []
        return len(rows),'records',rows
    if api.startswith('factors_') and isinstance(data,dict) and ('factors' in data or api in (
          'factors_valuation','factors_quality','factors_growth','factors_capital','factors_momentum',
          'factors_risk','factors_signal','factors_dividend','factors_scale','factors_sentiment','factors_all')):
        values=data.get('factors',data)
        columns=factor_columns().get(api,set())
        good=isinstance(values,dict) and (has_content({k:v for k,v in values.items() if k not in FACTOR_META}) if api=='factors_all' and 'factors' in data else
                                          any(has_content(values.get(k)) for k in columns))
        return (1,'single_record',[data]) if good else (0,'empty',[])
    if api.startswith('market_quote') or api in ('market_snapshot_all','market_bj_quote','market_hk_quote','market_kc_quote','market_fund_quote'):
        def quoted(record):
            return any(has_content(record.get(k)) for k in ('p','o','h','l','yc','pc','v','cje','pv'))
        rows=[r for r in snapshot_records(data) if quoted(r)]
        if rows:return len(rows),'records',rows
        if isinstance(data,dict) and quoted(data):return 1,'single_record',[data]
        return 0,'empty',[]
    if isinstance(data,dict):
        if isinstance(data.get('colNameList'),list) and isinstance(data.get('contentList'),list):
            columns=data['colNameList']
            if not all(isinstance(k,str) for k in columns) or len(set(columns))!=len(columns):
                return 0,'empty',[]
            rows=[dict(zip(columns,row)) if isinstance(row,list) else row for row in data['contentList']
                  if isinstance(row,dict) or (isinstance(row,list) and len(row)==len(columns))]
            return response_evidence('',rows)
        nested=[k for k in COLLECTIONS if isinstance(data.get(k),(dict,list))]
        if len(nested)==1 and not has_content({k:v for k,v in data.items() if k!=nested[0]}):
            return response_evidence('',data[nested[0]])
        # Include all groups of a mixed object. A time-only empty order book is still empty.
        return (1,'single_record',[data]) if has_content(data) else (0,'empty',[])
    if isinstance(data,list):
        rows=[r if isinstance(r,dict) else {'value':r} for r in data if has_content(r)]
        return len(rows),'records',rows
    return (1,'single_record',[{'value':data}]) if has_content(data) else (0,'empty',[])


def merge_quotes(snapshot, targeted, day):
    """Replace whole rows only with newer valid timestamps; never blend old fields."""
    out={r['code']:r for r in snapshot_records(snapshot)}
    for r in snapshot_records(targeted):
        stamp=quote_time(r.get('t'))
        old=quote_time(out.get(r['code'],{}).get('t'))
        if stamp and stamp.date().isoformat()==day and (old is None or stamp>=old):
            out[r['code']]=r
    return list(out.values())

def _audit_date(value):
    # strptime('%Y%m%d') accepts unpadded months and days, so a clock
    # like 145427 can otherwise be silently converted to 1454-02-07.
    if value is None or len(str(value)) < 8:
        return None
    return source_date(value)


def observation_dates(api,rows):
    date_fields=DATE_FIELDS
    if api.startswith('market_tick_'):
        date_fields=('d',*DATE_FIELDS)
    elif api.startswith('finance_') and any(r.get('plrq') for r in rows):
        date_fields=('plrq',)  # Public disclosure day. The statement period ends on jzrq.
    elif api=='basic_trade_calendar':
        date_fields=('value',)
    dates=set()
    for row in rows:
        # The anomaly feed assigns a business date to each event. Keep
        # multi-session responses separate even when their clocks coincide.
        fields=('dateId',) if api in ANOMALY_HISTORY and 'dateId' in row else date_fields
        for field in fields:
            if day := _audit_date(row.get(field)):
                dates.add(day)
    return sorted(dates)


def inspect_response(api, result, day, now=None):
    data = result.get('data')
    count,kind,rows=response_evidence(api,data)
    dates=observation_dates(api,rows)
    stamps = [r.get('t') or r.get('time') for r in rows]
    quote_states = dict(Counter(freshness(t, day, now)['state'] for t in stamps)) if api.startswith('market_quote') or api == 'market_snapshot_all' else {}
    issue=embedded_error(data) if result.get('ok') else None
    status='error' if issue=='source_error' or not result.get('ok') else 'ready' if count else 'empty'
    return {'status':status, **({'failure_class':issue} if issue else {}),
            'rows_or_keys':count, 'count_kind':kind, 'fields': sorted({k for r in rows for k in r if str(k).lower() not in SECRET})[:80],
            'first_date':dates[0] if dates else None,'last_date':dates[-1] if dates else None,
            'date_check':'contains_requested' if day in dates else 'other_dates' if dates else 'unverified',
            'quote_states':quote_states,'code':result.get('code'),
            'elapsed_ms':result.get('_meta',{}).get('elapsedMs'),
            'reason':('来源资源不存在（内层404）' if issue=='source_resource_missing' else '来源在业务体中返回错误' if issue else result.get('msg',''))}

def enrich_report(report, catalog, focused=None):
    items=[]
    for item in report.get('items',[]):
        meta=catalog['endpoints'].get(item['api'],{})
        # Older reports store only aggregate dates. A spurious HHMMSS-derived
        # range cannot be reconstructed from the requested day or receipt.
        if item['api'] in ANOMALY_HISTORY and any(
                item.get(key) and str(item[key])[:4] < '1900'
                for key in ('first_date','last_date')):
            item={**item,'first_date':None,'last_date':None,'date_check':'unverified'}
        items.append({**item,'category':item.get('category') or meta.get('category','未分类')})
    disabled=[
        dict(api='kline_latest',variant='minute',reason='lt上限5，默认返回日线；仅保留日线探针'),
        dict(api='kline_history',variant='1m/lt>60',reason='全天240根实测500；分钟改用VIP分段'),
        dict(api='kline_history',variant='1m/lt>60',reason='全天240根实测500；该接口用于5分钟'),
        dict(api='idx_bars_history',variant='1m',reason='2026-12-10 三指数分段返回500，保留指数5分钟与日线')]
    for entry in disabled:entry['status']='disabled'
    explanations={'upstream_5xx':'上游服务异常','invalid_response':'响应结构未通过核验',
                  'transport_error':'网络连接失败或未收到响应','request_4xx':'请求参数或服务端契约未通过','denied_403':'上游权限不足',
                  'authentication_401':'上游认证失败','rate_limit_429':'上游限流','timeout':'上游响应超时'}
    for r in items:
        if r.get('status')=='error':
            kind=r.get('failure_class')
            prefix=explanations.get(kind,'请求未获得有效行情响应')
            r['reason']=f"{prefix} · HTTP {r.get('http_status') or '未收到响应'} / {r.get('code') or '原因未提供'}"
    groups={}
    for r in items:
        counts=groups.setdefault(r['category'],{'total':0,'ready':0,'empty':0,'error':0,'untested':0})
        counts['total']+=1
        counts[r['status']]=counts.get(r['status'],0)+1
    return {**report,'items':items,'categories':groups,'disabled_variants':disabled,'focused':focused or {}}
