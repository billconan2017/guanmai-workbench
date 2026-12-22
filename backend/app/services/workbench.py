"""Independent workbench: audited evidence, explainable screens, frozen plans.
Read endpoints never fetch the vendor. No order execution lives in this module.
"""
import asyncio
import json
import logging
import math
import uuid
from datetime import date, datetime
from app.database import engine
from sqlalchemy import text
from app.liangmai.client import liangmai
from app.liangmai.parsing import records, snapshot_records, number, source_date, emotion_for_date, dragon_records
from app.services.data_evidence import SH, freshness
from app.services.pool_receipts import POOL_KEYS, pool_rows

log = logging.getLogger(__name__)

API_INFO = {
 'basic_stock_list': ('A股证券列表','股票范围核验','基础资料'),
 'basic_trade_calendar': ('交易日历','交易日定位','按年'),
 'market_snapshot_all': ('全市场快照','价格 / 成交额 / 量比 / 换手','连续交易时段按接口冷却周期刷新'),
 'stockpool_limit_up': ('涨停池','连板与行业线索','按交易日'),
 'stockpool_limit_down': ('跌停池','风险观察','按交易日'),
 'stockpool_broken_board': ('炸板池','分歧观察','按交易日'),
 'stockpool_strong': ('强势股池','候选范围','按交易日'),
 'auction_morning_grab_amount': ('竞价合并排行','竞价候选与抢筹金额','约09:26后'),
 'auction_morning_sector_pro': ('增强竞价板块','竞价方向','约09:26后'),
 'anomaly_emotion_cycle': ('情绪周期','复盘背景','按日核验'),
 'anomaly_popularity_rank': ('人气排行','关注度参考，不计入价格信号','当前榜单'),
 'lhb_daily': ('龙虎榜','盘后资金行为','盘后'),
 'sector_plate_code': ('板块目录','目录完整性核验','基础资料'),
 'flow_stock_history': ('个股资金历史','单股样本核验，暂不计分','按交易日'),
 'kline_history': ('前复权日线','MA20 / MA60 / 趋势','15:30—17:10更新'),
 'trade_daily_tips': ('今日交易提示','停牌 / 退市风险 / 交易异动','每日15:40发布，次日盘前取用'),
 'sector_csrc_industry': ('证监会行业行情','与同花顺主目录交叉核验，不替换','收盘复盘'),
 'sector_concept_list': ('概念板块行情','概念方向与领涨股旁证','收盘复盘'),
 'sector_index_list': ('概念指数目录','板块指数代码基础资料','每日16:20后'),
 'sector_primary_list': ('全量板块名称目录','申万/概念/GICS等板块名称基础资料','每日16:20后'),
}
# 无日期参数、日期只体现在行内源时间或发布时刻的接口：写路径必须与读路径同一条核验规则。
INGEST_GUARDED=('trade_daily_tips','sector_csrc_industry','sector_concept_list',
                'sector_index_list','sector_primary_list')

def _receipt_stamp(result):
    """收件时刻：优先用客户端记录的上游回执时间，缺省取当前上海时间。"""
    from app.services.data_evidence import quote_time
    meta=result.get('_meta') or {}
    for key in ('fetchedAt','providerAttemptedAt','roundStartedAt'):
        stamp=quote_time(meta.get(key))
        if stamp is not None:
            return stamp
    return datetime.now(SH)

def _not_published(api,payload,day,stamp):
    """未通过源日期核验时写给用户看的原因。"""
    if api=='trade_daily_tips':
        tip=payload.get('t') if isinstance(payload,dict) else None
        return f'上游尚未发布当日提示（收件 t={tip}，每日15:40发布）'
    if api in ('sector_index_list','sector_primary_list'):
        return (f'板块目录每日16:20更新；收件 {stamp.strftime("%m-%d %H:%M")} 早于发布时刻，'
                f'不记 {day} 当日目录')
    latest=max((source_date(r.get('t')) or '' for r in records(payload)),default='')
    return (f'上游尚未发布 {day} 板块行情（行内源时间 t={latest or "无"}，每日15:40发布），'
            f'不把历史板块行情记作当日证据')

RULE_VERSION='workbench-v1.0'
TASKS=set()
COLLECT_LOCK=asyncio.Lock()

async def save_evidence(api,day,result):
    payload=result.get('data')
    pool_at = None
    if api in POOL_KEYS and result.get('ok'):
        meta = result.get('_meta') or {}
        stamp = _receipt_stamp(result)
        now = datetime.now(SH)
        actual = not (result.get('_local') or meta.get('cacheHit') or meta.get('stale'))
        rows = pool_rows(api, payload, day, stamp) if actual and day <= stamp.date().isoformat() and stamp <= now else None
        if not rows:
            payload = None
            result = {**result, 'msg':'当日股池行未通过核验，等待下次收件'}
        else:
            payload = rows
            pool_at = stamp
    if api=='anomaly_emotion_cycle':
        item=emotion_for_date(payload,day)
        payload=[item] if item else []
    if api in INGEST_GUARDED and result.get('ok') and not result.get('_local'):
        # 无日期参数、日期只体现在行内源时间或发布时刻：写路径与读路径同一条核验规则。
        # 上游尚未发布当日数据时只能记 empty，绝不把昨日行情或旧目录写成当日 ready。
        from app.services.market_panels import qualified_source
        stamp=_receipt_stamp(result)
        if qualified_source(api,payload,day,stamp) is None:
            result={**result,'ok':True,'data':None,
                    'msg':_not_published(api,payload,day,stamp)}
            payload=None
    count=len(payload) if isinstance(payload,(list,dict)) else 0
    if api=='trade_daily_tips':
        # 当日提示是单条字典（t=日期+分组文本列表），不是多行记录。
        count=1 if result.get('ok') and isinstance(payload,dict) and payload.get('t') else 0
    status=('local' if result.get('_local') else 'ready') if result.get('ok') and count else 'empty' if result.get('ok') else 'error'
    # Only normalized safe client message is stored. Never serialize HTTP requests or credentials.
    async with engine.begin() as c:
        attempted=result.get('_meta',{}).get('providerAttemptedAt')
        if api=='market_snapshot_all' and attempted:
            from app.services.data_evidence import quote_time
            # The short receipt lock is independent of the 5k-row background minute transaction.
            await c.execute(text('SELECT pg_advisory_xact_lock(1296911957, CAST(:d AS int))'),
                            dict(d=int(day.replace('-',''))))
            existing=(await c.execute(text("""SELECT r.evidence_id,e.status,e.row_count FROM wb_feed_receipt r
                JOIN wb_evidence_history e ON r.evidence_id=e.id WHERE r.attempted_at=:at"""),
                dict(at=quote_time(attempted)))).first()
            if existing:
                return dict(api=api,status=existing.status,rows=existing.row_count,receipt_id=existing.evidence_id,
                            duplicate_receipt=True,message='该上游收件已保存')
        # A failed refresh must not erase a still-verifiable market observation
        # or the same session's exchange calendar. Archive the failed attempt below.
        # Keep its original timestamps; execution still checks each quote's age.
        retain=":keep AND wb_evidence.status IN ('ready','local')"
        await c.execute(text(f'''INSERT INTO wb_evidence(api,trade_date,status,payload,row_count,message,fetched_at)
            VALUES(:api,:day,:status,CAST(:payload AS JSONB),:count,:message,coalesce(CAST(:pool_at AS timestamptz),now()))
            ON CONFLICT(api,trade_date) DO UPDATE SET
            status=CASE WHEN {retain} THEN 'local' ELSE EXCLUDED.status END,
            payload=CASE WHEN {retain} THEN wb_evidence.payload ELSE EXCLUDED.payload END,
            row_count=CASE WHEN {retain} THEN wb_evidence.row_count ELSE EXCLUDED.row_count END,
            message=CASE WHEN {retain} THEN '本次更新失败，保留上次行情及原始时间；是否可用按源时间核验' ELSE EXCLUDED.message END,
            fetched_at=CASE WHEN {retain} THEN wb_evidence.fetched_at ELSE EXCLUDED.fetched_at END
            WHERE CAST(:pool_at AS timestamptz) IS NULL OR wb_evidence.fetched_at < EXCLUDED.fetched_at'''),
            dict(api=api,day=day,status=status,payload=json.dumps(payload,ensure_ascii=False),count=count,
                 pool_at=pool_at,message=result.get('msg',''),keep=(api in ('market_snapshot_all','basic_trade_calendar') or api in POOL_KEYS)
                 and status in ('empty','error')))
        archived=payload
        if status=='error':
            archived={'error_code':result.get('code'),'remote_calls':result.get('_meta',{}).get('remoteCalls'),
                      'retry_after_seconds':result.get('_meta',{}).get('retryAfterSeconds'),
                      'transport':result.get('_meta',{}).get('transport'),'elapsed_ms':result.get('_meta',{}).get('elapsedMs')}
            if api=='market_snapshot_all' and (audit:=result.get('_snapshot_audit',result.get('data'))):
                archived['source_packet']=audit
            if api=='market_snapshot_all':
                meta=result.get('_meta',{})
                for key in ('budgetScope','sourceApi','primaryError','standbySkipped','roundStartedAt'):
                    if meta.get(key) is not None:
                        archived[key]=meta[key]
        receipt=(await c.execute(text('''INSERT INTO wb_evidence_history(api,trade_date,status,payload,row_count)
            VALUES(:api,:day,:status,CAST(:payload AS JSONB),:count) RETURNING id,fetched_at'''),
            dict(api=api,day=day,status=status,payload=json.dumps(archived,ensure_ascii=False),count=count))).one()
        receipt_id=None
        if api=='market_snapshot_all':
            from app.services.feed_cadence import record_receipt
            receipt_id=await record_receipt(c,receipt.id,day,result,receipt.fetched_at)
    saved={'api':api,'status':status,'rows':count,'message':result.get('msg','')}
    if receipt_id is not None:
        saved['receipt_id']=receipt_id
    return saved

async def evidence(day):
    async with engine.connect() as c:
        rows=(await c.execute(text('SELECT * FROM wb_evidence WHERE trade_date=:d'),{'d':day})).mappings().all()
    return {r['api']:dict(r) for r in rows}


def code_of(r):
    code=str(r.get('code') or r.get('dm') or r.get('c') or r.get('thsCode') or '').split('.')[0]
    return code if len(code)==6 and code.isdigit() else None

def value(r,*keys):
    for k in keys:
        if r.get(k) is not None:return number(r[k])
    return None

def factor(label,points,maximum,value_text):
    return {'label':label,'points':None if points is None else round(points,1),'max':maximum,'value':value_text}

def score_short(row,phase):
    if phase=='pre':
        amt=row.get('auction_amount'); pct=row.get('auction_pct'); order=row.get('auction_order')
        fs=[factor('抢筹成交额',min(max(amt,0)/5e7,1)*40 if amt is not None else None,40,amt),
            factor('抢筹涨幅',min(max(pct,0)/5,1)*30 if pct is not None else None,30,pct),
            factor('委托金额',min(max(order,0)/1e8,1)*30 if order is not None else None,30,order)]
    else:
        amt=row.get('amount'); vr=row.get('volume_ratio'); pct=row.get('pct_chg'); p=row.get('price'); o=row.get('open')
        fs=[factor('成交活跃',min(max(amt,0)/5e8,1)*30 if amt is not None else None,30,amt),
            factor('量比',min(max(vr,0)/3,1)*25 if vr is not None else None,25,vr),
            factor('涨幅强度',min(max(pct,0)/5,1)*25 if pct is not None else None,25,pct),
            factor('开盘承接',20 if p>=o else 0,20,'站上开盘价' if p>=o else '低于开盘价') if p is not None and o is not None else factor('开盘承接',None,20,None)]
    return fs

def trend_factors(row,bars,cutoff,sessions=None):
    # Never use target day's incomplete daily candle for trend factors.
    clean={source_date(b.get('t')):b for b in records(bars) if source_date(b.get('t')) and source_date(b.get('t'))<=cutoff
           and value(b,'c') is not None and value(b,'c')>0 and value(b,'h') is not None and value(b,'h')>0}
    bs=[clean[k] for k in sorted(clean)]
    expected=set((sessions or [])[-65:])
    missing_sessions=expected-set(clean)
    if missing_sessions or len(bs)<65 or not bs or source_date(bs[-1]['t'])!=cutoff or row.get('price') is None:
        return [], {'bars':len(bs),'latest':source_date(bs[-1]['t']) if bs else None,'required':65,'cutoff':cutoff,'missing_sessions_count':len(missing_sessions)}
    closes=[value(b,'c') for b in bs]; ma20=sum(closes[-20:])/20;ma60=sum(closes[-60:])/60
    before=sum(closes[-25:-5])/20; high20=max(value(b,'h') for b in bs[-20:]);p=row['price']
    return [factor('均线排列',30 if ma20>ma60 else 0,30,f'MA20 {ma20:.2f} / MA60 {ma60:.2f}'),
            factor('价格位置',25 if p>ma20 else 0,25,f'价格 {p:.2f} / MA20 {ma20:.2f}'),
            factor('均线方向',25 if ma20>before else 0,25,'MA20较五日前上升' if ma20>before else 'MA20未上升'),
            factor('20日突破',20 if p>high20 else 0,20,f'前20日最高 {high20:.2f}')], {'bars':len(bs),'latest':cutoff,'ma20':round(ma20,2),'ma60':round(ma60,2),'high20':high20}

def screen_health(ev):
    health=[]
    for api,(name,use,timing) in API_INFO.items():
        if api=='kline_history':
            matched=[v for k,v in ev.items() if k.startswith('kline_history:')]
            health.append({'api':api,'name':name,'use':use,'timing':timing,'status':'ready' if any(v['status'] in ('ready','local') for v in matched) else 'untested','rows':sum(v['row_count'] for v in matched),'sample_stocks':len(matched)})
        else:
            e=ev.get(api,{})
            health.append({'api':api,'name':name,'use':use,'timing':timing,'status':e.get('status','untested'),'rows':e.get('row_count',0),'fetched_at':e.get('fetched_at'),'message':e.get('message','')})
    return health


async def screen_summary(day, phase):
    """The review and evidence pages only need receipts and verified pool counts."""
    pool_fields = {'limit_up': 'stockpool_limit_up', 'limit_down': 'stockpool_limit_down',
                   'broken': 'stockpool_broken_board'}
    async def receipts(date, with_calendar):
        payload_apis = list(pool_fields.values())
        if with_calendar:
            payload_apis.extend(('basic_trade_calendar', 'calendar_previous_year'))
        async with engine.connect() as conn:
            result = await conn.execute(text("""
                SELECT api, status, row_count, message, fetched_at,
                       CASE WHEN api = ANY(CAST(:apis AS text[])) THEN payload END AS payload
                FROM wb_evidence WHERE trade_date=:day
            """), {'apis': payload_apis, 'day': date})
            return {r['api']: dict(r) for r in result.mappings()}

    ev = await receipts(day, True)
    calendar = {source_date(value) for api in ('basic_trade_calendar', 'calendar_previous_year')
                if ev.get(api, {}).get('status') in ('ready', 'local')
                for value in (ev[api].get('payload') or [])}
    previous = max((d for d in calendar if d and d < day), default=None)
    context = (await receipts(previous, False) if previous else {}) if phase == 'pre' else ev
    market = {field: len(records(context[api].get('payload')))
              if context.get(api, {}).get('status') in ('ready', 'local') else None
              for field, api in pool_fields.items()}
    return {'date': day, 'phase': phase, 'is_trade_day': day in calendar,
            'previous_date': previous, 'market': market, 'health': screen_health(ev),
            'rule_version': RULE_VERSION}


async def build(day,phase='live',mode='short',*,include_minute_coverage=False,only_code=None):
    ev=await evidence(day)
    def data(api):return ev.get(api,{}).get('payload') if ev.get(api,{}).get('status') in ('ready','local') else []
    cal=(data('basic_trade_calendar') or [])+(data('calendar_previous_year') or [])
    days=sorted(d for raw in cal if (d:=source_date(raw)) and d<day) if isinstance(cal,list) else []
    previous=days[-1] if days else None
    context=await evidence(previous) if phase=='pre' and previous else ev if phase!='pre' else {}
    result, universe = await asyncio.to_thread(
        _score_screen, day, phase, mode, ev, context, days, previous, cal, only_code)
    if include_minute_coverage:
        from app.services.market_minute_coverage import latest_coverage
        coverage = await latest_coverage(day, universe=universe,
                                         is_trade_day=result['is_trade_day'] if cal else None)
        result['market_minute_coverage'] = coverage
        if phase == 'live' and day == datetime.now(SH).date().isoformat():
            from app.services.market_feed import describe_status
            feed = describe_status(coverage, liangmai.snapshot_circuit.status())
            result.update(market_feed=feed, requested_phase=phase, phase=feed['phase'])
    return result


def _score_screen(day, phase, mode, ev, context, days, previous, cal, only_code):
    from app.services.research import entry_policy
    def data(api):return ev.get(api,{}).get('payload') if ev.get(api,{}).get('status') in ('ready','local') else []
    def context_data(api):return context.get(api,{}).get('payload') if context.get(api,{}).get('status') in ('ready','local') else []
    pool=records(context_data('stockpool_limit_up')); strong=records(context_data('stockpool_strong'))
    pool_map={code_of(r):r for r in pool}; strong_map={code_of(r):r for r in strong}
    auctions={code_of(r):r for r in records(data('auction_morning_grab_amount')) if source_date(r.get('time'))==day}
    dragon_codes={code_of(r) for r in dragon_records(context_data('lhb_daily'))}
    pop={code_of(r):r for r in records(data('anomaly_popularity_rank'))} if phase!='pre' else {}
    identities={code_of(r):r for r in records(data('basic_stock_list'))}
    universe=set(identities)
    rows=[]
    from app.services.interface_audit import merge_quotes
    targeted=[r for k in ev if k.startswith('market_quote:') for r in records(data(k))]
    candidates=list(auctions.values()) if phase=='pre' else merge_quotes(snapshot_records(data('market_snapshot_all')),targeted,day)
    if phase!='pre':
        # Public batch leg: server-driven sina sweep fills codes the vendor
        # snapshot lacks or has gone stale on. Vendor timestamps always win.
        from app.chart_feed.sina_realtime import load_receipt
        from app.services.data_evidence import quote_time as _qt
        now=datetime.now(SH)
        if now.date().isoformat()==day:
            merged={r['code']:r for r in snapshot_records(candidates)}
            for code,row in load_receipt(day).items():
                if code not in universe:continue
                stamp=_qt(row.get('t'))
                if stamp is None or stamp.date().isoformat()!=day or stamp>now:continue
                old=_qt(merged.get(code,{}).get('t'))
                if old is None or stamp>=old:
                    merged[code]=row
            candidates=list(merged.values())
    for r in candidates:
        code=code_of(r)
        if not code or code not in universe or (only_code and code != only_code):continue
        if phase!='pre' and source_date(r.get('t'))!=day:continue
        if not code.startswith(('00','30','60','68','43','83','87','88','92')):continue
        p=pool_map.get(code) or strong_map.get(code) or {};a=auctions.get(code,{});popular=pop.get(code,{})
        from app.services.enrichment import membership
        from app.services import ths_taxonomy
        profile=membership(ev,code)
        ref=ths_taxonomy.classify(code) or {}
        pool_industry=p.get('hy') or p.get('hybk') or p.get('industry')
        vendor_industry=profile.get('industry') if profile.get('api')=='sector_of_stock' else None
        industry=pool_industry or vendor_industry or ref.get('industry') or '未归类'
        industry_code=ref.get('industry_code') if industry==ref.get('industry') else None
        industry_source=('stockpool' if pool_industry else 'sector_of_stock' if vendor_industry
                         else ref.get('industry_source') or 'ths_local' if ref.get('industry') else None)
        row={'code':code,'name':r.get('mc') or r.get('name') or r.get('n') or identities.get(code,{}).get('mc') or code,
             'industry':industry,'industry_code':industry_code,'industry_source':industry_source,
             'price':None if phase=='pre' else value(r,'p','price'),
             'pct_chg':None if phase=='pre' else value(r,'pc','pct_chg'),
             'amount':None if phase=='pre' else value(r,'cje','amount'),
             'volume_ratio':None if phase=='pre' else value(r,'lb','volume_ratio'),
             'turnover':None if phase=='pre' else value(r,'hs','turnover'),
             'open':None if phase=='pre' else value(r,'o','open'),
             'source_at':None if phase=='pre' else r.get('t'),
             'quote_api':r.get('_quote_api','market_snapshot_all'),
             'auction_pct':value(a,'qczf'),'auction_amount':value(a,'qccje'),'auction_order':value(a,'qcwtje'),
             'consecutive':value(p,'Lbc','lbc','consecutive'),
             'in_pool':code in pool_map,'strong':code in strong_map,
             'popularity':value(popular,'order'), 'tags':popular.get('tag',{}).get('concept_tag',[]) if isinstance(popular.get('tag'),dict) else []}
        if phase!='pre':row['tags']=list(dict.fromkeys(row['tags']+profile.get('concepts',[])))
        if phase=='pre':
            row['tags']=[label for cond,label in [(code in pool_map,'前日涨停'),(code in strong_map,'前日强势'),(code in dragon_codes,'前日龙虎榜')] if cond]
        if row['open'] is not None and row['open']<=0:row['open']=None
        if phase=='pre' and mode=='trend' and previous:
            old=[b for b in records(data('kline_history:'+code)) if source_date(b.get('t'))==previous]
            row['price']=value(old[-1],'c') if old else None
        row['freshness']=freshness(row['source_at'],day) if phase!='pre' else {'state':'auction','label':'早盘抢筹截面'}
        if phase!='pre':
            # Failover batches (market_quote_all shape) carry 换手 as `tr` and no
            # 量比. Never let the upstream shape decide whether a row can be scored.
            if row['turnover'] is None:row['turnover']=value(r,'tr')
            if row['volume_ratio'] is None:
                from app.services.local_metrics import volume_ratio as _local_ratio
                from app.services.data_evidence import quote_time as _qt
                at=_qt(row['source_at']) or datetime.now(SH)
                row['volume_ratio']=_local_ratio(code,day,at,row['amount'])
                if row['volume_ratio'] is not None:row['volume_ratio_source']='local_daily_amount'
        fs,trend=trend_factors(row,data('kline_history:'+code),previous,days) if mode=='trend' and previous else ([],{})
        if mode=='short':fs=score_short(row,phase)
        row['factors']=fs;row['trend']=trend
        known=sum(f['max'] for f in fs if f['points'] is not None)
        row['coverage']=known;row['score']=round(sum(f['points'] for f in fs),1) if fs and known==100 else None
        if phase!='pre' and row['freshness']['state'] in ('invalid','unknown','mismatch'):row['score']=None
        row['risks']=[]
        if 'ST' in row['name'].upper() or '退' in row['name']:row['risks'].append('风险名称标记')
        if row['in_pool']:row['risks'].append('涨停池标的，成交可得性需核验')
        if row['turnover'] is not None and row['turnover']>25:row['risks'].append('高换手')
        if mode=='trend' and not fs:row['risks'].append('历史不足或未更新，暂不评分')
        if phase!='pre' and row['freshness']['state']!='fresh':row['risks'].append(row['freshness']['label'])
        rows.append(row)
    rows.sort(key=lambda r:(r['score'] is not None,r['score'] or 0,r['amount'] or r['auction_amount'] or 0),reverse=True)
    industries={}
    for p in pool:
        label=p.get('hy') or p.get('hybk') or p.get('industry') or '未归类';industries[label]=industries.get(label,0)+1
    from app.services import ths_taxonomy
    whole_market=ths_taxonomy.industries(limit=90)
    industry_note=ths_taxonomy.source_note()
    health=screen_health(ev)
    emotion=records(data('anomaly_emotion_cycle'));dragon=dragon_records(data('lhb_daily'))
    calendar_days={source_date(d) for d in cal}
    is_trade_day=day in calendar_days
    # v9 I段：全市场家数唯一权威 breadth.py。竞价相位用当日同相位证据（昨日竞价），
    # 盘中/收盘用当日证据；与今日总览 market_mood 同源同值，不再按本批 rows 自算。
    from app.services import breadth as breadth_svc
    bw=breadth_svc.from_evidence(context if phase=='pre' else ev,previous if phase=='pre' else day)
    return {'entry_policy':entry_policy(day,is_trade_day=is_trade_day),'date':day,'is_trade_day':is_trade_day,'phase':phase,'mode':mode,'previous_date':previous,'context_date':previous if phase=='pre' else day,'rows':rows,'total':len(rows),
            'scored':sum(r['score'] is not None for r in rows),'health':health,'rule_version':RULE_VERSION,
            'market':{'up':bw['up'],'down':bw['down'],'flat':bw['flat'],'pool_total':bw['pool_total'],
                      'as_of':bw['as_of'],'caliber':bw['caliber'],
                      'limit_up':len(pool) if context.get('stockpool_limit_up',{}).get('status') in ('ready','local') else None,
                      'limit_down':len(records(context_data('stockpool_limit_down'))) if context.get('stockpool_limit_down',{}).get('status') in ('ready','local') else None,
                      'broken':len(records(context_data('stockpool_broken_board'))) if context.get('stockpool_broken_board',{}).get('status') in ('ready','local') else None,
                      'amount':sum(r['auction_amount' if phase=='pre' else 'amount'] or 0 for r in rows) if rows else None,'emotion':emotion[0] if emotion else None,'dragon_count':len(dragon)},
            'industries':[{'name':k,'count':v} for k,v in sorted(industries.items(),key=lambda x:x[1],reverse=True)[:12]],
            'industry_taxonomy':whole_market,'industry_taxonomy_note':industry_note,
            'auction_sectors':records(data('auction_morning_sector_pro'))[:20],
            'quote_time':ev.get('market_snapshot_all',{}).get('fetched_at'),
            'note':'规则分用于排序，不是上涨概率。短线与趋势分别计算；缺字段不补零、不按剩余权重放大。'}, universe

async def local_fallback(api,day,failure):
    """Fallback only to same-date known evidence; expose it as local, never fresh upstream."""
    if api in POOL_KEYS:
        # The atomic upsert keeps the previous receipt, while history records
        # the failed attempt. Re-saving the old rows here would reset their TTL.
        return failure
    old=(await evidence(day)).get(api,{})
    payload=old.get('payload') if old.get('status') in ('ready','local') else None
    if payload and api in INGEST_GUARDED:
        # 本地证据同样过源日期/发布时刻核验（按原始收件时间），
        # 不能把库里残留的昨日行情或早于发布时刻的旧目录当作今日本地证据。
        from app.services.market_panels import qualified_source
        if qualified_source(api,payload,day,old.get('fetched_at')) is None:
            payload=None
    if not payload and api in ('lhb_daily','anomaly_emotion_cycle'):
        from fastapi.encoders import jsonable_encoder
        async with engine.connect() as c:
            if api=='lhb_daily':
                rows=(await c.execute(text('SELECT trade_date, code, name, net_amount, buy_amount, sell_amount FROM dragon_tiger WHERE trade_date=:d'),{'d':day})).mappings().all()
                payload=jsonable_encoder([dict(r) for r in rows])
            else:
                r=(await c.execute(text('SELECT trade_date, emotion_score, limit_up_count, limit_down_count, seal_rate FROM emotion_cycle WHERE trade_date=:d'),{'d':day})).mappings().first()
                if r:payload=[{'date1':day,'dmqx':r['emotion_score'],'ztjs':r['limit_up_count'],'dtjs':r['limit_down_count'],'dbcgl':r['seal_rate']}]
    if payload:
        return {'ok':True,'data':payload,'_local':True,'msg':'上游本次失败，使用同日期本地证据；不代表接口本次成功'}
    return failure


def job_results_json(results):
    # Results may carry native datetimes (retained fetched_at, event created_at).
    # Plain json.dumps raised TypeError and left the job stuck in 'running' forever,
    # because the failure handler below serialized the same results and crashed again.
    from fastapi.encoders import jsonable_encoder
    return json.dumps(jsonable_encoder(results),ensure_ascii=False)

async def update_job(job,results,total,finished=False):
    async with engine.begin() as c:
        await c.execute(text('''UPDATE wb_jobs SET progress=:p,total=:total, results=CAST(:r AS JSONB),status=:s,
            finished_at=CASE WHEN :done THEN now() ELSE NULL END WHERE id=:id'''),
            {'p':len(results),'total':total,'r':job_results_json(results),'s':'done' if finished else 'running','done':finished,'id':job})

async def collect(job,day,stage,codes):
    results=[]
    async with COLLECT_LOCK:
        try:
            if stage=='paper_live':
                from app.services.execution_desk import run
                item=await run(day)
                await update_job(job,[item],1,True)
                return
            if stage=='paper':
                from app.services.paper_observer import run
                item=await run(day)
                await update_job(job,[item],1,True)
                return
            extra_total=0
            if stage=='execution':
                calls=[]
                for code in codes:
                    compact=day.replace('-','')
                    calls.extend([('minute_5:'+code,'kline_history',{'full_code':code,'interval':'5','cq':'n','st':compact+'093000','et':compact+'100000','lt':20}),('limit_prices:'+code,'kline_stop_price_history',{'full_code':code,'st':compact,'et':compact,'lt':5})])
            elif stage=='history':
                ev=await evidence(day)
                if ev.get('calendar_previous_year',{}).get('status') not in ('ready','local'):
                    prior=await liangmai.call('basic_trade_calendar',{'year':str(int(day[:4])-1)},ttl=3600)
                    results.append(await save_evidence('calendar_previous_year',day,prior))
                    extra_total=len(results)
                    ev=await evidence(day)
                cal=(ev.get('basic_trade_calendar',{}).get('payload') or [])+(ev.get('calendar_previous_year',{}).get('payload') or [])
                previous=max((source_date(d) for d in cal if source_date(d) and source_date(d)<day),default=None)
                if not previous or ev.get('basic_trade_calendar',{}).get('status') not in ('ready','local'):
                    # A standalone history request must bootstrap its own calendar.
                    for year,key in [(day[:4],'basic_trade_calendar'),(str(int(day[:4])-1),'calendar_previous_year')]:
                        r=await liangmai.call('basic_trade_calendar',{'year':year},ttl=3600)
                        results.append(await save_evidence(key,day,r))
                        if r.get('ok'):cal+=r.get('data') or []
                    previous=max((source_date(d) for d in cal if source_date(d) and source_date(d)<day),default=None)
                    extra_total=len(results)
                if not previous:
                    results.append({'status':'missing','message':'交易日历不可用，未猜测上一交易日；日线采集未执行'})
                    await update_job(job,results,len(results),True)
                    return
                calls=[('kline_history:'+code,'kline_history',{'full_code':code,'interval':'d','cq':'f','lt':500,'et':previous.replace('-','')}) for code in codes]
                # Membership has no historical parameter: only collect it for today's evidence.
                if day==datetime.now(SH).date().isoformat():
                    calls.extend(('sector_of_stock:'+code,'sector_of_stock',{'ts_code':code}) for code in codes if ev.get('sector_of_stock:'+code,{}).get('status')!='ready')
            elif stage=='intraday':
                ev=await evidence(day)
                end=day.replace('-','')+'150000'
                if day==datetime.now(SH).date().isoformat():
                    end=min(end,datetime.now(SH).strftime('%Y%m%d%H%M%S'))
                calls=[('intraday_5:'+code,'kline_history',{'full_code':code,'interval':'5','cq':'n','st':day.replace('-','')+'093000','et':end,'lt':60}) for code in codes]
                # A minute series cannot supply yesterday's reference price. Fetch it once
                # per session when neither the symbol quote nor market snapshot has valid yc.
                if day==datetime.now(SH).date().isoformat():
                    from app.services.intraday_chart import previous_close_for
                    calls.extend(('market_quote:'+code,'market_quote',{'ts_code':code}) for code in codes if previous_close_for(ev,code,day) is None)
            elif stage=='watchquote':
                calls=[('market_quote:'+code,'market_quote',{'ts_code':code}) for code in codes]
            elif stage=='quote':
                calls=[('market_snapshot_all','market_snapshot_all',{})]
            else:
                calls=[('basic_trade_calendar','basic_trade_calendar',{'year':day[:4]}),('basic_stock_list','basic_stock_list',{})]
                if day[5:7]=='01':
                    # Previous December is needed to identify the previous session in early January.
                    prior=await liangmai.call('basic_trade_calendar',{'year':str(int(day[:4])-1)},ttl=3600)
                    await save_evidence('calendar_previous_year',day,prior)
                if stage=='review' and day[5:7]=='12':
                    prior=await liangmai.call('basic_trade_calendar',{'year':str(int(day[:4])+1)},ttl=3600)
                    await save_evidence('calendar_next_year',day,prior)
                if stage!='pre':
                    calls.extend((api,api,{'trade_date':day}) for api in ['stockpool_limit_up','stockpool_limit_down','stockpool_broken_board','stockpool_strong'])
                if day==datetime.now(SH).date().isoformat() and stage!='pre':
                    calls.extend([(api,api,{}) for api in ['market_snapshot_all','anomaly_popularity_rank']])
                if stage in ('pre','live'):
                    calls.extend([('auction_morning_grab_amount','auction_morning_grab_amount',{'tradeDate':day,'period':'0','type':'1'}),('auction_morning_sector_pro','auction_morning_sector_pro',{'tradeDate':day})])
                if stage in ('live','review'):calls.append(('anomaly_emotion_cycle','anomaly_emotion_cycle',{}))
                if stage=='review':calls.append(('lhb_daily','lhb_daily',{'date':day}))
                if stage=='review':
                    calls.append(('trade_daily_tips','trade_daily_tips',{}))
                    # 证监会/概念口径只作交叉核验；主目录仍是同花顺（sector_catalog）。
                    # 交易提示/板块行情每日15:40发布，目录每日16:20更新（长TTL避免同日重复消耗额度）。
                    calls.extend((api,api,{}) for api in ('sector_csrc_industry','sector_concept_list','sector_index_list','sector_primary_list'))
            if stage=='pre':calls.sort(key=lambda item:0 if item[0]=='auction_morning_grab_amount' else 1)
            async with engine.begin() as c:await c.execute(text('UPDATE wb_jobs SET total=:n WHERE id=:id'),{'n':len(calls),'id':job})
            for key,api,params in calls:
                if api=='market_snapshot_all' and day==datetime.now(SH).date().isoformat():
                    from app.services.market_feed import refresh
                    results.append(await refresh(day,live_only=stage in ('live','quote')))
                    await update_job(job,results,len(calls)+extra_total)
                    continue
                ttl={'basic_trade_calendar':3600,'basic_stock_list':86400,'market_snapshot_all':60,
                     'trade_daily_tips':3600,'sector_index_list':21600,'sector_primary_list':21600}.get(api,0)
                if api=='auction_morning_grab_amount':
                    from app.services.auction_evidence import collect as collect_auction
                    r=await collect_auction(day)
                else:
                    r=await liangmai.call(api,params,ttl=ttl)
                if api=='market_quote' and r.get('ok') and isinstance(r.get('data'),dict):
                    r={**r,'data':[{**r['data'],'dm':params['ts_code'],'_quote_api':'market_quote'}]}
                if not r.get('ok') and api!='market_snapshot_all':r=await local_fallback(key,day,r)
                item=await save_evidence(key,day,r);results.append(item)
                await update_job(job,results,len(calls)+extra_total)
                if stage=='pre' and api=='auction_morning_grab_amount' and item.get('status')=='ready':
                    # Freeze while the auction window is open; ancillary backfills must not delay it.
                    from app.services.paper_observer import freeze
                    frozen=await freeze(day)
                    extra_total+=1
                    results.append({'api':'auction_signal_freeze','status':'ready','freeze':frozen})
                    await update_job(job,results,len(calls)+extra_total)
                if stage=='pre' and api=='basic_trade_calendar' and r.get('ok'):
                    calendar_ev=await evidence(day)
                    calendar_rows=r.get('data',[])+(calendar_ev.get('calendar_previous_year',{}).get('payload') or [])
                    prev=max((source_date(d) for d in calendar_rows if source_date(d) and source_date(d)<day),default=None)
                    if prev:
                        extra_total+=5
                        await update_job(job,results,len(calls)+extra_total)
                        for base_api in ('stockpool_limit_up','stockpool_limit_down','stockpool_broken_board','stockpool_strong','lhb_daily'):
                            base=await liangmai.call(base_api,{'date' if base_api=='lhb_daily' else 'trade_date':prev},ttl=3600)
                            if not base.get('ok'):base=await local_fallback(base_api,prev,base)
                            base_item=await save_evidence(base_api,prev,base)
                            base_item['date']=prev;results.append(base_item)
                            await update_job(job,results,len(calls)+extra_total)
            if stage=='history' and day==datetime.now(SH).date().isoformat() and datetime.now(SH).hour>=15:
                completed=sorted({d for raw in cal if (d:=source_date(raw)) and d<=day})
                if completed and completed[-1]==day:
                    from app.services.daily_warehouse import refresh_chart_snapshot
                    extra_total+=len(codes)
                    for code in codes:
                        chart=await refresh_chart_snapshot(code,day,completed[-500:])
                        results.append(dict(api='chart_daily:'+code,
                                            status='ready' if chart and chart.get('end')==day else 'missing'))
                        await update_job(job,results,len(calls)+extra_total)
            if stage in ('pre','live','review'):
                try:
                    from app.services import classify
                    from app.services.research import REPORT_DIR
                    await asyncio.to_thread(classify.publish_day,day,await evidence(day),report_dir=REPORT_DIR)
                except Exception:
                    log.exception('Classification archive failed day=%s', day)
            # v9 A段：review 末尾挂派生层重建 + market_snapshot/breadth JSON。
            # 失败单独记日志，不影响既有收件；不改 already_run 门控、不新建 cron。
            if stage=='review':
                try:
                    from app.services import derive, market_mood
                    ev_final=await evidence(day)
                    cal_rows=(ev_final.get('basic_trade_calendar',{}).get('payload') or [])+(ev_final.get('calendar_previous_year',{}).get('payload') or [])
                    prev_day=max((d for d in (source_date(x) for x in cal_rows) if d and d<day),default=None)
                    prev_ev=await evidence(prev_day) if prev_day else {}
                    mood=market_mood.summarize(ev_final,prev_ev,day,prev_day)
                    fin=await asyncio.to_thread(derive.finalize_day,day,ev_final,mood)
                    verified=fin['derive']['periods']['5m'].get('verified_symbols')
                    if verified is not None and verified<5000:
                        async with engine.begin() as c:
                            await c.execute(text('''INSERT INTO data_gaps(dataset,key,reason,backfillable)
                                VALUES('derive_coverage',:day,:why,false) ON CONFLICT DO NOTHING'''),
                                dict(day=day,why=f'原生分钟覆盖 {verified}/5000，仅供看图'))
                    extra_total+=1
                    results.append({'api':'derive_finalize','status':'ready',
                                    'rows':{p:v['rows'] for p,v in fin['derive']['periods'].items()},
                                    'breadth':{k:fin['breadth'][k] for k in ('up','down','flat','pool_total')}})
                    await update_job(job,results,len(calls)+extra_total)
                except Exception:
                    log.exception('derive_finalize failed day=%s', day)
                    results.append({'api':'derive_finalize','status':'error','message':'派生层构建失败，不影响既有收件'})
            if stage=='review' and day==datetime.now(SH).date().isoformat():
                from app.services.index_charts import refresh_daily_cache
                from app.services.panel_delivery import schedule
                schedule('index-close',[day],lambda:refresh_daily_cache(day),ttl=600)
            await update_job(job,results,len(calls)+extra_total,True)
        except Exception:
            # Do not persist raw exception text (may contain URLs or connection details).
            results.append({'status':'error','message':'采集未完成，请检查数据源状态、日期和数据库'})
            async with engine.begin() as c:
                await c.execute(text("UPDATE wb_jobs SET status='failed',results=CAST(:r AS JSONB),finished_at=now() WHERE id=:id"),{'id':job,'r':job_results_json(results)})

async def start_job(day,stage,codes):
    from app.services.market_session import status as session_status
    session=await session_status(day,fetch=True)
    if not session['is_trade_day']:
        return {'ok':False,'state':session['state'],'message':'所选日期休市或交易日历未确认；请选择实际交易日补采'}
    async with engine.begin() as c:
        # Serialize admissions, including across HTTP workers. Expired jobs may be retried.
        await c.execute(text("SELECT pg_advisory_xact_lock(889919009)"))
        active=(await c.execute(text("SELECT id FROM wb_jobs WHERE status='running' AND created_at>now()-interval '20 minutes' LIMIT 1"))).scalar()
        if active:return {'ok':False,'message':'已有采集任务正在执行','job_id':active}
        job=uuid.uuid4().hex
        await c.execute(text("INSERT INTO wb_jobs(id,status,stage,trade_date,total) VALUES(:id,'running',:stage,:d,0)"),{'id':job,'stage':stage,'d':day})
    task=asyncio.create_task(collect(job,day,stage,codes));TASKS.add(task);task.add_done_callback(TASKS.discard)
    return {'ok':True,'job_id':job}


async def recover_jobs():
    """Single-worker deployment: interrupted jobs must not remain running forever."""
    async with engine.begin() as c:
        await c.execute(text("""UPDATE wb_jobs SET status='failed',finished_at=now(),
            results=results || '[{"status":"error","message":"服务重启中断了采集，请重新同步"}]'::jsonb
            WHERE status='running'"""))
