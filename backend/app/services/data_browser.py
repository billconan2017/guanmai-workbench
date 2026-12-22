"""On-demand read-only vendor research, isolated from strategy evidence and orders."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from datetime import datetime
from functools import lru_cache
from app.liangmai.client import liangmai
from app.liangmai.contracts import prepare
from app.liangmai.parsing import dragon_records, source_date
from app.services.interface_audit import inspect_response, response_evidence, observation_dates, embedded_error
from app.services.data_evidence import SH, quote_time
from app.services.data_purpose import purpose, availability

CATALOG=json.loads((Path(__file__).resolve().parents[1]/'liangmai/research_catalog.json').read_text())['endpoints']
from app.services import research_bars
research_bars.directory(CATALOG)
ROOT=Path.home()/'.local/share/guanmai/research'
# 单股全历史日序列（无日期参数，但每行自带日期 t，一次返回全部历史）。历史上下文日
# 可以直接取网关（同一份完整序列），读取收件时按 t<=所选日 裁剪。
DATED_SERIES=frozenset(('market_limit_perf','auction_limit_perf'))
LOCK=asyncio.Lock()

def key_for(api,params):
    return hashlib.sha256(json.dumps([api,params],sort_keys=True,ensure_ascii=False).encode()).hexdigest()

def store(key,value=None):
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=ROOT/'data_queries.sqlite3'
    # File creation mode must not depend on the web process umask.
    fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600);os.close(fd)
    with sqlite3.connect(path,timeout=5) as c:
        c.execute('CREATE TABLE IF NOT EXISTS queries (key TEXT PRIMARY KEY, value TEXT NOT NULL, saved TEXT NOT NULL)')
        if value is not None:
            previous=c.execute('SELECT value FROM queries WHERE key=?',(key,)).fetchone()
            for receipt in ([json.loads(previous[0]),value] if previous else [value]):
                stamp=quote_time(receipt.get('fetched_at'))
                if (not stamp or stamp>datetime.now(SH) or receipt.get('status') not in ('ready','local')
                        or not receipt.get('rows') or receipt.get('requested_date')):
                    continue
                # An undated upstream query is reproducible only on the day it was observed.
                # Keep its source/report dates inside the receipt, distinct from this index.
                archive_key='asof/'+stamp.astimezone(SH).date().isoformat()+'/'+key
                c.execute('''INSERT INTO queries VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET
                          value=excluded.value,saved=excluded.saved WHERE excluded.saved>=queries.saved''',
                          (archive_key,json.dumps(receipt,ensure_ascii=False),stamp.astimezone(SH).isoformat()))
            c.execute('INSERT OR REPLACE INTO queries VALUES(?,?,?)',(key,json.dumps(value,ensure_ascii=False),datetime.now(SH).isoformat()))
            c.execute("""DELETE FROM queries WHERE key NOT LIKE 'asof/%' AND key NOT IN
                         (SELECT key FROM queries WHERE key NOT LIKE 'asof/%' ORDER BY saved DESC LIMIT 500)""")
        row=c.execute('SELECT value FROM queries WHERE key=?',(key,)).fetchone()
    return json.loads(row[0]) if row else None

def clean(value):
    if isinstance(value,dict):return {k:clean(v) for k,v in value.items() if k.lower() not in {'token','password','secret','authorization','api_key','apikey'}}
    if isinstance(value,list):return [clean(v) for v in value]
    if isinstance(value,str):
        token=liangmai.settings.liangmai_token
        return value.replace(token,'[REDACTED]') if token else value
    return value

def factor_rows(api,data):
    if not isinstance(data,dict) or not isinstance(data.get('factors'),dict):
        return table_data(data,api),[]
    values=data['factors'];fields=CATALOG[api]['fields']
    metadata={'code','name','theme','trade_date','update_time','report_period','calc_version'}
    expected=[k for k in fields if k not in metadata]
    keys=list(values) if api=='factors_all' or not expected else expected
    row={k:v for k,v in data.items() if k!='factors'}
    row.update({k:values.get(k) for k in keys})
    warnings=[]
    absent=[k for k in expected if k not in values] if api!='factors_all' else []
    if absent:warnings.append('文档字段未返回：'+', '.join(absent))
    if not data.get('update_time') or not data.get('calc_version'):
        warnings.append('缺少计算完成时间或口径版本，不能核验当时可用性')
    if expected and set(values)-set(expected):
        warnings.append('服务端同时返回其他类别因子；指标卡仅展示本类别文档字段，完整值保留在原始数据')
    if not response_evidence(api,data)[0]:
        warnings.append('此样本没有本类别可核验的因子值')
        return [],warnings
    return [row],warnings

def table_data(data,api=''):
    return response_evidence(api,data)[2]

def cached_display(saved):
    """Recheck previously saved display rows without refetching or losing truncated counts."""
    if saved and len(saved.get('rows') or [])==1 and (issue:=embedded_error(saved['rows'][0])):
        return {**saved,'status':'empty' if issue=='source_resource_missing' else 'error','rows':[],'total_rows':0,
                'message':'来源资源不存在（内层404）' if issue=='source_resource_missing' else '来源在业务体中返回错误',
                'receipt_state':issue}
    if (saved and not saved.get('first_date') and not saved.get('truncated') and saved.get('rows')
            and saved.get('api','').startswith(('market_tick_','finance_'))):
        dates=observation_dates(saved['api'],saved['rows'])
        if dates:
            saved={**saved,'first_date':dates[0],'last_date':dates[-1]}
            if saved['api'].startswith('finance_') and any(row.get('plrq') for row in saved['rows']):
                saved['source_date_basis']='披露日'
    if saved and saved.get('api')=='auction_one_word_limit' and len(saved.get('rows') or [])==1:
        envelope=saved['rows'][0]
        if isinstance(envelope,dict) and isinstance(envelope.get('todayList'),list):
            rows=table_data(envelope,'auction_one_word_limit')
            return {**saved,'rows':rows,'total_rows':len(rows),'status':'ready' if rows else 'empty',
                    'auction_counts':{k:envelope[k] for k in ('dtCount','zt1Count','zt2Count') if k in envelope}}
    if not saved or saved.get('shape_checked') or saved.get('status') not in ('ready','local') or saved.get('truncated'):
        return saved
    rows=saved.get('rows',[])
    api=saved.get('api','')
    if len(rows)==1 and isinstance(rows[0],dict) and api!='lhb_daily':
        prior=rows[0]
        if api.startswith('factors_') and isinstance(saved.get('raw_factors'),dict):
            data={**prior,'factors':saved['raw_factors']}
            rows=factor_rows(api,data)[0]
        else:
            rows=table_data(prior,api)
    else:
        rows=table_data(rows,api)
    return {**saved,'rows':clean(rows),'total_rows':len(rows),'status':saved['status'] if rows else 'empty'}


@lru_cache(maxsize=2)
def _past_measurements(files):
    """Previous completed reports prove a dated parameter set worked, even if the raw rows expired."""
    by_api={}
    for filename,_,_ in files:
        try:
            report=json.loads(Path(filename).read_bytes())
        except (OSError,ValueError):
            continue
        if not report.get('total') or report.get('completed')!=report['total']:
            continue
        for row in report.get('items',[]):
            count=row.get('rows_or_keys') or 0
            kind=row.get('count_kind')
            fields=row.get('fields') or []
            legacy=not kind and row.get('api','').startswith(('holding_','lhb_')) and fields and count>len(fields)
            if (row.get('status')!='ready' or not count or row.get('http_status')!=200
                    or (kind not in ('records','single_record') and not legacy)):
                continue
            params=row.get('params') or {}
            day=next((d for k in ('date','tradeDate','trade_date','endDate','et') if (d:=source_date(params.get(k)))),None)
            if not day and params.get('quarter') and params.get('year'):
                quarter_end={'1':'03-31','2':'06-30','3':'09-30','4':'12-31'}.get(str(params['quarter']))
                if quarter_end:
                    day=source_date(str(params['year'])+'-'+quarter_end)
            stamp=row.get('tested_at')
            if not day or not quote_time(stamp):
                continue
            api=row['api']
            if stamp<=by_api.get(api,{}).get('tested_at',''):
                continue
            by_api[api]=dict(status='ready',sample_date=day,tested_at=stamp,params=params,
                             rows_or_keys=count,origin='audit_measurement',count_kind=kind or 'legacy_measurement',
                             report=Path(filename).name,details_verified=False)
    return by_api


def _retained_sample(api):
    from app.services.audit_samples import read
    saved=read(api)
    if not saved:
        return None
    count=saved.get('total_rows') or 0
    zero=bool(api=='auction_one_word_limit' and saved.get('verified_zero'))
    if not count and not zero:
        return None
    day=saved.get('eligible_day') or saved.get('observed_day')
    if not day:
        return None
    return dict(status='ready',sample_date=day,params=saved.get('params',{}),rows_or_keys=count,
                tested_at=saved.get('fetched_at'),observed_day=saved.get('observed_day'),origin='audit_sample',
                verified_zero=zero,details_verified=True)


def catalog():
    from app.services.research import audit_report, REPORT_DIR
    files=sorted(REPORT_DIR.glob('interface_audit*.json'))
    previous=_past_measurements(tuple((str(p),p.stat().st_mtime_ns,p.stat().st_size) for p in files))
    audit=audit_report();checks={r['api']:r for r in audit.get('items',[])}
    items=[]
    for api,meta in CATALOG.items():
        a=checks.get(api,{})
        if meta.get('compatibility'):
            a=research_bars.sample(api) or {}
            if a:
                day=a['sample_date'].replace('-','')
                a['params']={'index_full' if api=='idx_bars_history' else 'full_code':research_bars.SAMPLES[api][0],
                             'interval':'5','cq':'n','lt':48,'st':day+'093000','et':day+'150000'}
        sample=a.get('historical_sample') or {}
        verified_history=(sample.get('status')=='ready' and (sample.get('rows_or_keys') or 0)>0
                          and sample.get('sample_date') and not sample.get('archived_report'))
        historical=sample if verified_history else None
        if a.get('status') in ('empty','error'):
            recorded=previous.get(api)
            if recorded and (not a.get('tested_at') or recorded['tested_at']<a['tested_at']):
                historical=historical or recorded
            historical=_retained_sample(api) or historical
        failed_case=next((case for case in reversed(a.get('attempts',[])) if case.get('status') in ('empty','error')
                          and case.get('params')!=a.get('params')),None)
        other_attempt={k:failed_case.get(k) for k in ('status','params','tested_at','code','http_status')} if failed_case else None
        items.append({**meta,'other_sample_attempt':other_attempt,'verified_history':historical,**purpose(api,meta),'availability':availability(a),'sample_params':({'code':a.get('params',{}).get('code') or a.get('params',{}).get('ts_code','600198')} if api=='market_tick_today' else a.get('params',{})),
                      'probe':{k:a.get(k) for k in ('tested_at','last_source_at','last_date','date_basis','date_check','comparison_date')},'audit':{k:a.get(k) for k in ('status','tested_at','params','sample_date','rows_or_keys','code','http_status','failure_class','first_date','last_date','reason')},
                      'usage':'因子研究 / 个股详情' if api.startswith('factors_') else '分类数据查询；是否纳入策略以策略页为准'})
    return {'items':items,'active_run':audit.get('active_run'),'disabled_variants':audit.get('disabled_variants',[]),'audit_as_of':audit.get('as_of'),'sample_date':audit.get('sample_date'),'audit_total':audit.get('total',len(items)),'audit_completed':audit.get('completed',0),'counts':audit.get('counts',{}),'completed':audit.get('completed',0),'total':len(items)}


def visible_catalog(full, observations):
    """The latest actual response decides visibility; definitions remain available to collectors."""
    result=[]
    disabled=[]
    without_sample=[]
    for item in full['items']:
        audit=item['audit'];latest=observations.get(item['api'])
        if latest and quote_time(latest.get('tested_at')) and (not quote_time(audit.get('tested_at')) or quote_time(latest['tested_at'])>quote_time(audit['tested_at'])):
            if latest.get('per_sample') and latest.get('status') not in ('ready','local') and audit.get('status')=='ready':
                item={**item,'recent_collection':latest}
            else:
                audit={**audit,**latest}
        if audit.get('status') in ('empty','error') and item.get('verified_history'):
            sample=item['verified_history']
            # Keep the actual failed request separately. Older dates and report periods never become today's receipt.
            item={**item,'recent_collection':audit,'sample_params':sample['params']}
            confirmed_zero=(item['api']=='auction_one_word_limit' and sample.get('verified_zero')
                            and sample.get('details_verified') and audit['status']=='empty'
                            and audit.get('http_status')==200
                            and source_date((audit.get('params') or {}).get('tradeDate'))==sample['sample_date'])
            if confirmed_zero:
                item.pop('recent_collection',None)
            audit={**sample,'status':'local' if confirmed_zero else 'historical'}
        if audit.get('status')=='error':
            disabled.append(dict(api=item['api'],name=item.get('name',item['api']),status='disabled',
                                 reason=audit.get('reason') or '最近实测未取得有效响应',
                                 tested_at=audit.get('tested_at'),code=audit.get('code'),
                                 http_status=audit.get('http_status'),failure_class=audit.get('failure_class')))
        published_zero=(item['api']=='auction_one_word_limit' and audit.get('verified_zero') and audit.get('details_verified'))
        if audit.get('status') not in ('ready','local','historical') or (not (audit.get('rows_or_keys') or 0)>0 and not published_zero):
            if audit.get('status')!='error':
                without_sample.append(dict(api=item['api'],name=item.get('name',item['api']),
                     status=audit.get('status') or 'untested',tested_at=audit.get('tested_at'),
                     reason='该组参数返回空样本' if audit.get('status')=='empty' else '尚无非空的核验回执'))
            continue
        result.append({**item,'audit':audit,'availability':availability(audit)})
    counts={s:sum(i['audit']['status']==s for i in result) for s in ('ready','local','historical')}
    return {**full,'items':result,'disabled':disabled,'without_sample':without_sample,'total':len(result),'completed':len(result),'counts':counts,'hidden':len(full['items'])-len(result)}


async def active_catalog():
    from sqlalchemy import text
    from app.database import engine
    async with engine.connect() as c:
        rows=(await c.execute(text("""SELECT api,status,row_count,fetched_at,
                CASE WHEN jsonb_typeof(payload)='object' THEN payload END AS envelope
            FROM (SELECT DISTINCT ON(api) api,status,row_count,fetched_at,payload FROM wb_evidence
                WHERE api=ANY(CAST(:apis AS text[])) ORDER BY api,fetched_at DESC) latest"""),
            {'apis':list(CATALOG)})).mappings().all()
    observed={r['api']:dict(per_sample=True,status=r['status'],rows_or_keys=r['row_count'],tested_at=r['fetched_at'].astimezone(SH).isoformat()) for r in rows}
    for row in rows:
        if row['envelope'] is not None and row['status'] in ('ready','local'):
            count=response_evidence(row['api'],row['envelope'])[0]
            observed[row['api']].update(rows_or_keys=count,status=row['status'] if count else 'empty')
    def queries():
        path=ROOT/'data_queries.sqlite3'
        if not path.exists():return []
        with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=5) as c:
            return [json.loads(r[0]) for r in c.execute("SELECT value FROM queries WHERE key NOT LIKE 'asof/%' ORDER BY saved")]
    last_queries={}
    for r in await asyncio.to_thread(queries):
        r=cached_display(r)
        api=r.get('api');stamp=r.get('served_at') or r.get('fetched_at') or ''
        if not api or not stamp:continue
        last_queries[api]=dict(status=r.get('status'),tested_at=stamp)
        # A query for one symbol and date can have no events, while other symbols have data.
        if r.get('status') in ('ready','local') and r.get('total_rows',0)>0 and stamp>observed.get(api,{}).get('tested_at',''):
            observed[api]=dict(status=r['status'],rows_or_keys=r['total_rows'],tested_at=stamp)
    directory=visible_catalog(catalog(),observed)
    for item in directory['items']:
        item['last_query']=last_queries.get(item['api'])
    return directory

async def receipt_display(api, params, symbol, context_day):
    from app.services import research_receipts
    rec=await research_receipts.read(api,params,context_day)
    if not rec:return None
    attempt=rec['last_attempt']
    if not rec['checked']:
        state=(attempt or {}).get('state','local_unavailable' if rec['db_unavailable'] else 'uncollected')
        texts={'local_limited':'本地额度已满，未向上游发送','rate_limited':'上游限流',
               'rejected':'上游拒绝此请求','error':'请求失败','empty':'已采集，该样本没有记录',
               'local_unavailable':'本地业务收件暂时不可读','uncollected':'所选条件尚无本地业务收件'}
        detail=texts.get(state,'收件日期或参数未能核验')
        return {'api':api,'params':params,'status':'empty' if state=='empty' else 'error' if state in ('local_limited','rate_limited','rejected','error') else 'untested',
                'receipt_state':state,'message':detail,'last_attempt':attempt,'requested_date':rec['day'],'rows':[],'total_rows':0}
    payload,at,origin=rec['checked']
    rows=table_data(payload,api)
    if symbol:
        rows=[r for r in rows if str(r.get('thsCode') or r.get('code') or '').split('.')[0]==symbol
              and source_date(r.get('endDate') or r.get('date'))==rec['day']]
    warnings=[]
    if attempt and quote_time(attempt['at'])>at and attempt['state'] not in ('ready','local'):
        warnings.append('同日较晚的尝试未取得新数据，保留已核验收件')
    return {'api':api,'source_api':api,'params':params,'status':'local' if rows else 'empty','receipt_state':'verified' if rows else 'empty',
            'receipt_origin':origin,'fetched_at':at.isoformat(),'receipt_at':at.isoformat(),
            'served_at':datetime.now(SH).isoformat(),'requested_date':rec['day'],'date_check':'verified_receipt',
            'cache_hit':True,'last_attempt':attempt,'warnings':warnings,'shape_checked':True,
            'message':'本地已核验的当日收件' if rows else '已核验的当日收件中无匹配记录',
            'scope':'此处展示所选交易日的已核验本地收件。','rows':clean(rows[:500]),'total_rows':len(rows),'truncated':len(rows)>500}

def clip_series(saved, day):
    rows=[r for r in (saved.get('rows') or []) if isinstance(r,dict) and (d:=source_date(r.get('t'))) and d<=day]
    if not rows:
        return None
    dates=sorted({source_date(r.get('t')) for r in rows})
    stored=(saved.get('served_at') or saved.get('fetched_at') or '')[:10]
    return {**saved,'rows':rows,'total_rows':len(rows),'requested_date':day,
            'first_date':dates[0],'last_date':dates[-1],'date_check':'contains_requested',
            'message':f'完整历史日序列，按不超过 {day} 的记录裁剪（收件日 {stored or "未标注"}）'}


async def query(api,params,refresh=False,symbol=None,context_day=None):
    if api not in CATALOG:raise ValueError('接口不在公开只读目录中')
    api,params=prepare(api,params)
    if len(json.dumps(params))>4000:raise ValueError('查询参数过长')
    if symbol is not None and (api!='lhb_daily' or len(symbol)!=6 or not symbol.isascii() or not symbol.isdigit()):
        raise ValueError('个股筛选仅支持每日龙虎榜及六位股票代码')
    key=key_for(api,{**params,'_symbol':symbol} if symbol else params)
    explicit=next((d for k in ('trade_date','tradeDate','date','et','endDate') if (d:=source_date(params.get(k)))),None)
    if context_day and explicit and explicit!=context_day:
        raise ValueError('查询止日或交易日期与页面日期不一致')
    if context_day and refresh and not explicit and context_day!=datetime.now(SH).date().isoformat() and api not in DATED_SERIES:
        raise ValueError('上游不支持按此日期查询，历史日请读取本地收件')
    # The directory must not consume the sampler's reserved minute. It remains
    # read-only during the continuous sessions and the intervening recess.
    if refresh and api in ('market_snapshot_all','market_quote_all'):
        now = datetime.now(SH)
        if now.weekday()<5 and '09:30'<=now.strftime('%H:%M')<'15:00':
            local = await query(api,params,False,symbol,context_day or now.date().isoformat())
            return {**local,'message':'盘中全市场采集由统一任务负责，仅显示本地收件'}
    if not refresh:
        saved=cached_display(await asyncio.to_thread(store,key))
        saved_stamp=quote_time(saved.get('fetched_at') or saved.get('served_at')) if saved else None
        if saved and api in DATED_SERIES and context_day:
            saved=clip_series(saved, context_day)
        elif saved and context_day and not explicit and (not saved_stamp or saved_stamp.date().isoformat()!=context_day):
            saved=None
        if context_day and not explicit and (not saved or saved.get('status') not in ('ready','local')):
            earlier=await asyncio.to_thread(store,'asof/'+context_day+'/'+key)
            if earlier:
                saved={**earlier,'receipt_origin':'research_observation','observed_day':context_day,
                       'receipt_at':earlier['fetched_at'],'cache_hit':True,
                       'message':'按采集日留存的查询回执，行情与报告日期见源数据',
                       'last_attempt':(saved or {}).get('last_attempt')}
        receipt=await asyncio.to_thread(research_bars.read,api,params,context_day) if api in research_bars.LOCAL_READ else None
        if receipt is None:receipt=await receipt_display(api,params,symbol,context_day)
        if receipt and receipt.get('receipt_origin') and (not saved or saved.get('status') not in ('ready','local')
                or (quote_time(receipt['fetched_at']) and (not quote_time(saved.get('fetched_at')) or quote_time(receipt['fetched_at'])>=quote_time(saved['fetched_at'])))):
            return receipt
        if not symbol and (not saved or saved.get('status') not in ('ready','local')):
            from app.services.audit_samples import read as read_sample
            sample=await asyncio.to_thread(read_sample,api,params,context_day or explicit or datetime.now(SH).date().isoformat())
            if sample:
                return {**sample,'message':'当日同参数实测样本','last_attempt':(receipt or saved or {}).get('last_attempt')}
        return saved or receipt or {'api':api,'status':'untested','receipt_state':'uncollected','rows':[],'total_rows':0,'message':'所选参数尚无可核验的本地收件'}
    async with LOCK:
        result=await liangmai.call(api,params,ttl=60 if not api.startswith('factors_') else 900,timeout=60)
        requested_error=None;source_api=api
        themes={'factors_valuation','factors_quality','factors_growth','factors_momentum','factors_capital',
                'factors_signal','factors_risk','factors_dividend','factors_scale','factors_sentiment'}
        if api in themes and not result.get('ok') and str(result.get('code')) in {'network_error','deadline_exceeded','500','502','503','504'}:
            requested_error=result.get('code')
            backup=await liangmai.call('factors_all',params,ttl=900,timeout=60)
            if backup.get('ok') and isinstance(backup.get('data'),dict) and isinstance(backup['data'].get('factors'),dict):
                expected=set(CATALOG[api]['fields'])-{'code','name','trade_date','update_time','report_period','calc_version','theme'}
                if any(backup['data']['factors'].get(k) is not None for k in expected):
                    result=backup;source_api='factors_all'
        requested=next((d for k in ('trade_date','tradeDate','date','et','endDate') if (d:=source_date(params.get(k)))),None)
        info=inspect_response(api,result,requested or datetime.now(SH).date().isoformat())
        payload=clean(result.get('data'))
        rows,warnings=factor_rows(api,payload) if api.startswith('factors_') else (table_data(payload,api),[])
        rows=clean(rows) if result.get('ok') else []
        if symbol and result.get('ok'):
            # The gateway returns all stocks grouped by listing reason. Keep the stock/date
            # filter local and apply it before the display row limit.
            rows=[r for r in dragon_records(payload)
                  if str(r.get('thsCode') or r.get('code') or r.get('dm')).split('.')[0]==symbol
                  and source_date(r.get('endDate') or r.get('trade_date') or r.get('date'))==requested]
            if not rows:
                info['status']='empty'
                warnings.append('该日已返回的榜单中无此股记录' if info['date_check']=='contains_requested' else '尚无可核对的该日榜单')
        if api=='trade_daily_tips':
            # 官方每日15:40发布；发布前返回的是昨日提示，不得冒充所选日。
            tip_day=source_date(payload.get('t')) if isinstance(payload,dict) else None
            if result.get('ok') and tip_day and context_day and tip_day!=context_day:
                info['status']='empty';rows=[]
                warnings.append(f'上游尚未发布所选日提示（收件 t={tip_day}，每日15:40发布）')
        if source_api!=api:warnings.insert(0,'原接口调用失败（'+str(requested_error)+'），改用单股全因子中的同名字段；不代表原接口正常')
        if api in DATED_SERIES and rows:
            # 单股全历史按日期升序返回：保留最近 500 条而不是最早的 500 条，否则所选日附近根本没数据。
            rows=sorted(rows,key=lambda r:str(r.get('t') or ''))
            if len(rows)>500:
                rows=rows[-500:]
                warnings.append('完整历史日序列超过 500 条，仅保留最近 500 条')
            info['last_date']=max((d for r in rows if (d:=source_date(r.get('t')))),default=info.get('last_date'))
        out={'shape_checked':True,'api':api,'source_api':source_api,'requested_error':requested_error,'params':params,'status':'local' if source_api!=api and rows else info['status'],'message':result.get('msg'),
             'fetched_at':result.get('_meta',{}).get('fetchedAt'),
             'served_at':datetime.now(SH).isoformat(),'cache_hit':result.get('_meta',{}).get('cacheHit',False),
             'code':result.get('code'),'first_date':info['first_date'],'last_date':info['last_date'],
             'warnings':warnings,'raw_factors':payload.get('factors') if isinstance(payload,dict) and api.startswith('factors_') else None,
             'requested_date':requested,'date_check':info['date_check'],'total_rows':len(rows),'rows':rows[:500], 'truncated':len(rows)>500,
             'scope':'当前接口响应，非所选历史日的已知信号；查询数据不会自动加入策略分数或历史回测。'}
        if embedded_error(payload):
            out.update(message=info['reason'],receipt_state=info['failure_class'])
        if api=='auction_one_word_limit' and isinstance(payload,dict):
            out['auction_counts']={k:payload[k] for k in ('dtCount','zt1Count','zt2Count') if k in payload}
        if api.startswith('finance_') and any(r.get('plrq') for r in rows):
            out['source_date_basis']='披露日'
        meta=result.get('_meta',{})
        if not result.get('ok'):
            code=str(result.get('code') or '')
            remote=meta.get('remoteCalls')
            state='error'
            if code in ('429','60036'):
                state='local_limited' if remote==0 else 'rate_limited' if remote else 'limited'
            elif code in ('invalid_request','401','403','422'):
                state='rejected'
            out['last_attempt']=dict(state=state,code=code,at=out['served_at'],remote_calls=remote,
                                     retry_after=meta.get('retryAfterSeconds'),budget_scope=meta.get('budgetScope'))
        out['message']=clean(out['message'])
        # Bounded local research storage; preserve failure without showing an old value as success.
        if len(json.dumps(out,ensure_ascii=False))>5_000_000:
            out['rows']=[];out['truncated']=True;out['message']='响应超过展示上限，请缩小查询范围'
        await asyncio.to_thread(store,key,out)
        return out
