"""Probe every read-only endpoint in the official OpenAPI; never store credentials or raw data."""
import asyncio,json,re,time,os,sys,argparse,hashlib,logging
from collections import Counter
from contextlib import AsyncExitStack
import fcntl
from datetime import datetime,date
from pathlib import Path
import httpx
from dotenv import dotenv_values
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.services.interface_audit import inspect_response
from app.liangmai.parsing import records,snapshot_records
from app.services.data_evidence import SH,quote_time


def sample_params(op,day):
    params={}
    api=op['operationId']
    for p in op.get('parameters',[]):
        k=p['name']
        if k in ('token','api'):continue
        if not p.get('required') and k not in ('lt','interval','cq'):continue
        value=p.get('example',p.get('schema',{}).get('default'))
        if k in ('trade_date','tradeDate','date','startDate','endDate'):value=day.replace('-','') if p.get('x-format')=='YYYYMMDD' else day
        if k=='year':value=str(int(day[:4])-1) if any(x['name']=='quarter' for x in op.get('parameters',[])) else day[:4]
        if k=='quarter':value='4'
        if k=='lt':value=5
        if k=='interval' and api.startswith('fund_'):value='Day'
        if value is None:raise ValueError('No documented example: '+k)
        params[k]=value
    if api.startswith('auction_tail_'):
        params['period']='1'
        params['type']={'amount':'1','turnover':'2','close':'3','change':'4'}[api.rsplit('_',1)[-1]]
    return params

PRIORITY = ['market_quote','market_quote_multi','market_quote_pro','market_five','kline_vip_history',
            'kline_history','kline_latest','kline_stop_price_history','lhb_daily']
# Retired operations stay in the official spec but are never probed again.
RETIRED = {'market_tick_today': '逐笔当日接口三个交易日零 verified，采集车道已删除'}
CALENDAR_KEYS = ('date','trade_date','tradeDate','startDate','endDate')


def sample(op, day, alternate=False):
    api=op['operationId']
    params=sample_params(op,day)
    if api in ('market_quote','market_quote_pro','market_five'):
        params['ts_code']='600198'
    if api=='idx_bars_history':
        params.pop('full_code',None)
        params['index_full']='000001.SH'
    if api=='market_quote_multi':params['stock_codes']='600198,000555'
    if api in ('kline_vip_history','kline_history','kline_latest','kline_stop_price_history'):
        params.update(full_code='600198',lt=5)
        if api=='kline_vip_history':params['interval']='1'
        if api=='kline_history':params['interval']='5'
        if api=='kline_latest':params['interval']='d'  # Only the daily probe is retained.
        if api!='kline_latest':
            compact=day.replace('-','')
            if api=='kline_stop_price_history':params.update(st=compact,et=compact)
            else:params.update(st=compact+'093000',et=compact+'100000')
    if alternate:
        if params.get('ts_code') in ('600000','600519','000001'):params['ts_code']='600036'
        if params.get('fund_code')=='510300':params['fund_code']='000001'
        if params.get('year') and params.get('quarter'):
            params.update(year=day[:4],quarter='2')
    return params


def date_basis(api, params, tested_at, sample_day):
    if api in ('fund_kline_latest','fund_ma_latest') and str(params.get('interval','')).lower() in ('day','d'):
        return sample_day,'completed_daily_sample'
    if (api.startswith('market_quote') or api in ('market_tick_bj_today','market_five',
            'market_snapshot_all','kline_latest','market_indicator','fund_intraday_valuation') or
            api.endswith(('_quote','_five','_realtime','_latest'))):
        return tested_at[:10],'live_sample'
    if any(k in params for k in (*CALENDAR_KEYS,'st','et')):return sample_day,'dated_sample'
    return None,'published_data'


def failure(status,code):
    for value in (str(status),str(code)):
        if value in ('401','403','429'):
            return {'401':'authentication_401','403':'denied_403','429':'rate_limit_429'}[value]
        if value.isdecimal() and 500<=int(value)<600:return 'upstream_5xx'
    if status is None and code in ('network_error','transport_error'):return 'transport_error'
    if status is None and code in ('timeout','deadline_exceeded'):return 'timeout'
    if code=='60036':return 'provider_60036'
    if status and 400<=status<500:return 'request_4xx'
    return 'invalid_response' if code=='invalid_response' else 'business_code'


def probe_timeout(api, configured):
    # These historical routes returned their first complete response after ~22s
    # (沪港通) and a terminal HTTP 502 after ~31s (机构汇总) on 2026-12-11.
    minimum={'market_snapshot_all':35,'market_quote_all':30,
             'northbound_hk_history_sh':45,'holding_institution_summary':45}
    return max(configured,minimum.get(api,0))


def compare_dates(row, sample_day):
    day,basis=date_basis(row['api'],row.get('params',{}),row['tested_at'],sample_day)
    row.update(comparison_date=day,date_basis=basis)
    if not day:row['date_check']='not_date_scoped'
    elif day in (row.get('first_date'),row.get('last_date')):row['date_check']='contains_requested'
    elif row.get('last_date') and (day>row['last_date'] or day<row['first_date']):row['date_check']='other_dates'


def atomic(path, payload):
    draft=path.with_suffix('.tmp')
    with open(draft,'w',encoding='utf-8',opener=lambda name,flags:os.open(name,flags,0o600)) as f:
        json.dump(payload,f,ensure_ascii=False,indent=2)
    draft.replace(path)


async def run(args):
    config=dotenv_values(Path.home()/'.config/guanmai/runtime.env')
    token=config.get('LIANGMAI_TOKEN') or os.environ.get('LIANGMAI_TOKEN')
    if not token:raise SystemExit('缺少本地量脉凭据')
    for key,value in config.items():
        if value is not None:os.environ.setdefault(key,value)
    from app.liangmai.client import LiangmaiClient
    from app.liangmai.bucket import history_lane,daily_history_active
    logging.getLogger('httpx').setLevel(logging.WARNING)
    out=Path(args.output);out.parent.mkdir(parents=True,exist_ok=True)
    checkpoint=out.with_name('.'+out.name+'.checkpoint')
    spacing=max(1.5,args.spacing,60/max(1,int(config.get('LIANGMAI_SAFE_RATE') or 120)))
    if not (args.day and args.previous_day):
        # Resolve actual exchange sessions, including holidays, for unattended runs.
        os.environ.update({k:v for k,v in config.items() if v is not None})
        if config.get('GUANMAI_STATE'):os.environ['PG_HOST']=str(Path(config['GUANMAI_STATE'])/'socket')
        os.environ['PG_PASSWORD']=''
        from app.services.market_session import stored_calendar
        from app.database import engine
        try:calendar=sorted(set(await stored_calendar()))
        finally:await engine.dispose()
        now=datetime.now(SH);today=now.date().isoformat()
        closed=[d for d in calendar if d<today or (d==today and now.strftime('%H:%M')>='15:30')]
        if not closed:raise SystemExit('交易日历不足，请显式传入 --day 和 --previous-day')
        if not args.day:args.day=closed[-1]
        previous=[d for d in closed if d<args.day]
        if not previous:raise SystemExit('缺少上一交易日，请传入 --previous-day')
        if not args.previous_day:args.previous_day=previous[-1]
    if args.quarter and not re.fullmatch(r'20[0-9]{2}-Q[1-4]',args.quarter):
        raise SystemExit('--quarter 应为 YYYY-Q1 至 YYYY-Q4')
    if date.fromisoformat(args.previous_day)>=date.fromisoformat(args.day):
        raise SystemExit('上一样本日必须早于主样本日')
    async with AsyncExitStack() as stack:
        guard=stack.enter_context(out.with_suffix('.audit.lock').open('a'))
        try:fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SystemExit('同一目录核验正在运行')
        http=await stack.enter_async_context(httpx.AsyncClient(trust_env=False,timeout=args.timeout,follow_redirects=False))
        gateway=LiangmaiClient()
        await gateway.connect()
        stack.push_async_callback(gateway.close)
        lane=history_lane.set('historical')
        stack.callback(history_lane.reset,lane)
        observed_http={}
        async def observe(response):
            observed_http[response.request.url.path.rsplit('/',1)[-1]]=response.status_code
        gateway._http.event_hooks['response'].append(observe)  # Only status and capability name, no query or payload.
        reused={}
        measurements={}
        def wire_key(api,params):
            return (api,json.dumps(params,sort_keys=True,separators=(',',':')))
        async def request(api,params):
            key=wire_key(api,params)
            if key in reused:return reused.pop(key)
            while True:
                while daily_history_active():await asyncio.sleep(15)
                observed_http.clear()
                packet=await gateway.chart_request(api,params,timeout=probe_timeout(api,args.timeout),on_attempt=None)
                meta=packet['_meta']
                if not meta.get('remoteCalls') and meta.get('retryAfterSeconds',0)>0:
                    await asyncio.sleep(max(1,min(1800,meta['retryAfterSeconds'])))
                    continue
                if meta.get('sourceApi')=='market_quote_all' and api=='market_snapshot_all':
                    if observed_http.get('market_quote_all') is not None:
                        reused[wire_key('market_quote_all',{})]=(packet,observed_http['market_quote_all'])
                    return {'ok':False,'code':meta['primaryError'],'_meta':{'remoteCalls':1}},observed_http.get(api)
                return packet,observed_http.get(api)
        spec_error=None
        spec_source='local_file' if args.spec else 'live_documentation'
        if args.spec:
            spec=json.loads(Path(args.spec).read_text())
        else:
            try:
                response=await http.get('https://liangmai.pro/docs')
                response.raise_for_status()
                match=re.search(r'id="lm-openapi-spec">(.*?)</script>',response.text,re.S)
                if not match:
                    raise ValueError('missing specification')
                spec=json.loads(match[1])
            except (httpx.HTTPError,ValueError) as exc:
                if not getattr(args,'fallback_spec',None):
                    raise
                spec=json.loads(Path(args.fallback_spec).read_text())
                spec_source='local_fallback'
                spec_error=type(exc).__name__
        digest=hashlib.sha256(json.dumps(spec,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        ops=[v['post'] for path,v in spec['paths'].items() if 'post' in v]
        if not ops:raise SystemExit('目录无可核验的 POST 操作')
        from app.liangmai.contracts import ENDPOINTS as known  # verified read-only capabilities, including later index endpoints
        ops.sort(key=lambda o:PRIORITY.index(o['operationId']) if o['operationId'] in PRIORITY else len(PRIORITY))
        items={}
        if args.resume or args.retest:
            prior_path=checkpoint if checkpoint.exists() else out
            if prior_path.exists():
                old=json.loads(prior_path.read_text())
                if old.get('sample_date')==args.day and old.get('spec_sha256')==digest:
                    items={r['api']:r for r in old['items']}
        for api,r in items.items():
            if r.get('params') is not None:
                measurements[wire_key(api,r['params'])]=r
        next_at=0.
        operations={op['operationId']:op for op in ops}
        exemplars={}
        def report(running):
            values=sorted(items.values(),key=lambda r:r['api'])
            return dict(as_of=datetime.now(SH).isoformat(),sample_date=args.day,source='https://liangmai.pro/docs',
                        spec_sha256=digest,spec_source=spec_source,spec_error=spec_error,total=len(ops),completed=len(items),running=running,spacing_seconds=spacing,
                        scope='官方目录只读调用。记录数或对象键数由 count_kind 区分，数据日期与样本日期独立核验。空样本不能证明接口不可用。',
                        counts=dict(Counter(r['status'] for r in values)),items=values)
        async def probe(op,day,alternate=False,quarter=None):
            nonlocal next_at
            api=op['operationId']
            base=dict(api=api,name=op.get('summary',api),category=op.get('tags',['未分类'])[0],
                      history_parameters=[p['name'] for p in op.get('parameters',[]) if p['name'] in (*CALENDAR_KEYS,'st','et','year','quarter')])
            if api in RETIRED:
                return dict(**base,status='untested',reason=RETIRED[api],rows_or_keys=0)
            if api not in known or not re.fullmatch(r'[a-z0-9_]+',api):
                return dict(**base,status='untested',reason='不在已核实的只读行情目录',rows_or_keys=0)
            try:params=sample(op,day,alternate)
            except ValueError:return dict(**base,status='untested',reason='缺少已验证的样本参数',rows_or_keys=0)
            if quarter and 'quarter' in params and 'year' in params:
                params['year'],params['quarter']=quarter.split('-Q')
            parent={'sector_member_list':'sector_concept_code','flow_sector_history':'sector_concept_code',
                    'auction_morning_sector_members':'auction_morning_sector',
                    'auction_morning_sector_members_pro':'auction_morning_sector_pro',
                    'lhb_stock_trader_records':'lhb_daily'}.get(api)
            if api=='lhb_stock_trader_records' and alternate:parent='lhb_trader_records'
            if parent:
                if (parent,day) not in exemplars:
                    dep=await probe(operations[parent],day)
                    if dep.get('example_code'):exemplars[(parent,day)]=dep['example_code']
                value=exemplars.get((parent,day))
                if value:
                    params['bkCode' if parent.startswith('auction_') or parent=='sector_concept_code' else 'code']=value
                    base['sample_dependency']={'api':parent,'matched_code':value,**({'scope':'current_directory'} if parent=='sector_concept_code' else {'day':day})}
            key=wire_key(api,params)
            if key in measurements and api not in args.recheck:
                return dict(measurements[key])
            await asyncio.sleep(max(0,next_at-time.monotonic()))
            start=time.monotonic();next_at=start+spacing
            now=datetime.now(SH);status=None
            try:
                result,status=await request(api,params)
                ok,code,data=result['ok'],str(result['code']),result.get('data')
                codes=result['_meta'].get('upstreamCodes',[])
                if not re.fullmatch(r'[a-zA-Z0-9_]{1,48}',code):code='invalid_response'
                from app.services.interface_audit import response_evidence
                day_check=date_basis(api,params,now.isoformat(),day)[0] or day
                meta=inspect_response(api,dict(ok=ok,code=code,data=data,msg='调用成功' if ok else '业务或HTTP返回错误'),day_check,now)
                meta.update(code=code,failure_class=meta.get('failure_class') if ok else failure(status,code),wire_calls=result['_meta'].get('remoteCalls'))
                if not ok and not result['_meta'].get('remoteCalls') and status is None:
                    meta.update(status='untested',reason='本地未发出请求：'+code)
                elif not ok:
                    meta['reason']=f"HTTP {status if status is not None else '未收到响应'} / {code} · {meta['failure_class']}"

                if api in ('auction_morning_sector','auction_morning_sector_pro','lhb_daily','lhb_trader_records','sector_concept_code'):
                    _,_,parent_rows=response_evidence(api,data)
                    if api=='sector_concept_code':
                        candidates=[str(r.get('plateCode','')) for r in parent_rows]
                    elif api.startswith('auction_'):
                        candidates=[str(r.get('bkCode','')) for r in parent_rows if str(r.get('date',''))[:10]==day]
                    elif api=='lhb_daily':
                        candidates=[str(r.get('thsCode','')).split('.')[0] for r in parent_rows if str(r.get('endDate',''))[:10]==day]
                    else:
                        candidates=[str(r.get('gpdm','')).split('.')[0] for r in parent_rows if str(r.get('rq',''))[:10]==day]
                    matches=[c for c in candidates if re.fullmatch(r'[0-9]{6}|BK[0-9]{4}',c)]
                    if matches:
                        exemplars[(api,day)]='600198' if '600198' in matches else matches[0]
                        meta['example_code']=exemplars[(api,day)]
                if ok and (meta.get('status')=='ready' or api=='auction_one_word_limit'):
                    from app.services.audit_samples import save
                    meta['local_sample']=await asyncio.to_thread(save,api,params,data,meta,day,
                                         result['_meta'].get('fetchedAt'),token)
                # Audit report contains metadata. The private sample store is separately bounded and redacted.
                if api in PRIORITY:
                    _,_,flat=response_evidence(api,data)
                    meta['fields']=sorted({k for r in flat for k in r if re.fullmatch(r'[a-zA-Z0-9_]{1,32}',k)})[:80]
                    source_times=[t.isoformat() for r in flat if (t:=quote_time(r.get('t') or r.get('time')))]
                    if source_times:meta.update(first_source_at=min(source_times),last_source_at=max(source_times))
                    if api=='market_quote_multi':
                        meta['returned_codes']=sorted({r['code'] for r in snapshot_records(data) if r['code'] in params['stock_codes'].split(',')})
                meta['comparison_date']=day_check
                meta['upstream_codes']=[c for c in codes if str(c).isdigit() and len(str(c))<=8]
            except httpx.TimeoutException:
                meta=dict(status='error',code='timeout',failure_class='timeout',rows_or_keys=0,reason='请求超出等候时间')
            except (httpx.HTTPError,ValueError,TypeError):
                meta=dict(status='error',code='network_error',failure_class='transport_or_decode',rows_or_keys=0,reason='网络或响应解析失败')
            meta.update(sample_date=day,tested_at=now.isoformat(),params=params,http_status=status,elapsed_ms=round((time.monotonic()-start)*1000))
            result=base|meta
            compare_dates(result,day)
            measurements[key]=result
            return result
        for op in ops:
            api=op['operationId']
            correction=items.get(api,{}).get('count_kind') in ('object_keys','grouped_records') and not items[api].get('date_basis')
            if api not in items or correction or api in args.recheck:
                old=items.get(api)
                items[api]=await probe(op,args.day,quarter=args.quarter if api.startswith('holding_') else None)
                if old:
                    items[api]['attempts']=[*old.get('attempts',[]),{k:v for k,v in old.items() if k not in ('attempts','fields')}]
                    items[api]['prior_measurement']=dict(status=old['status'],tested_at=old['tested_at'],
                        reported_count=old['rows_or_keys'],count_kind=old.get('count_kind'))
                atomic(checkpoint,report(True))
                print(len(items),api,items[api]['status'],flush=True)
        for op in ops:
            api=op['operationId'];item=items[api]
            if item['status'] not in ('empty','error') or (item.get('attempts') and not args.retest):continue
            result=await probe(op,args.previous_day,True)
            if result.get('tested_at')==item.get('tested_at'):continue
            result['attempts']=[*item.get('attempts',[]),{k:v for k,v in item.items() if k not in ('attempts','fields')}]
            items[api]=result;atomic(checkpoint,report(True))
            print('复核',api,result['status'],flush=True)
        if args.history_report:
            old_report=json.loads(Path(args.history_report).read_text())
            for old in old_report.get('items',[]):
                row=items.get(old['api'],{})
                if row.get('status')!='empty' or old['status']!='ready' or not old.get('tested_at') or not old.get('rows_or_keys'):continue
                old_day=(old.get('params') or {}).get('tradeDate')
                if old_day and old['api'].startswith('risk_') and old_day<args.day:
                    case=await probe(operations[old['api']],old_day)
                    row['historical_sample']={k:case[k] for k in ('sample_date','tested_at','params','status','rows_or_keys','count_kind','code') if k in case}
                else:
                    row['historical_sample']={k:old[k] for k in ('tested_at','params','status','rows_or_keys','code') if k in old}
                    row['historical_sample']['archived_report']=Path(args.history_report).name
        for row in items.values():
            compare_dates(row,row.get('sample_date',args.previous_day if row.get('attempts') else args.day))
        atomic(out,report(False))
        checkpoint.unlink(missing_ok=True)
        print('COMPLETE',report(False)['counts'],flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--timeout',type=float,default=15)
    p.add_argument('--spec');p.add_argument('--fallback-spec');p.add_argument('--resume',action='store_true');p.add_argument('--retest',action='store_true')
    p.add_argument('--recheck',action='append',default=[],help='复核指定目录项，可重复');p.add_argument('--spacing',type=float,default=1.5);p.add_argument('--previous-day')
    p.add_argument('--quarter',metavar='YYYY-QN',help='机构持仓采用指定的已披露季度')
    p.add_argument('--history-report');p.add_argument('--day');p.add_argument('--output',default='data/research/interface_audit.json')
    asyncio.run(run(p.parse_args()))
