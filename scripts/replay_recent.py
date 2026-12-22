"""Reconstruct last five completed sessions. Cached raw evidence stays in ignored data/."""
import asyncio,json,sys,hashlib,argparse
from pathlib import Path
from datetime import datetime
from collections import Counter
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.services.recent_replay import POLICY,choose_candidates,evaluate,filter_comparisons
from app.services.workbench import code_of
from app.services.data_evidence import SH
from app.liangmai.client import LiangmaiClient
from app.config import get_settings
from app.liangmai.parsing import records,source_date,dragon_records
ROOT=Path(__file__).resolve().parents[1]/'data/research';CACHE=ROOT/'recent_evidence';OUT=ROOT/'recent_replay.json'
OPTIONS=None
async def main():
 # Strict gate: this replay writes trade evidence, so it must be told which
 # decision instant it is replaying. Refuse before any network call instead of
 # silently reading everything the vendor happens to know today.
 if not OPTIONS or not OPTIONS.as_of:
  raise SystemExit('缺少 as_of：replay_recent 必须显式传入 --as-of（决策时点），否则拒绝产出回测证据')
 as_of=datetime.fromisoformat(OPTIONS.as_of).replace(tzinfo=SH) if len(OPTIONS.as_of)<=19 else datetime.fromisoformat(OPTIONS.as_of)
 ROOT.mkdir(parents=True,exist_ok=True);CACHE.mkdir(exist_ok=True)
 client=LiangmaiClient(get_settings().model_copy(update={'liangmai_max_attempts':1,'liangmai_safe_rate':45}));await client.connect()
 report={'generated_at':datetime.now(SH).isoformat(),'policy':POLICY,'days':[],'trades':[],'calls':[],'complete':False,
 'as_of':as_of.isoformat(),'strict':True,
 'note':'事后重建的固定规则模拟，非历史已发推荐、非真实成交。前日热点池部分响应不含日期，依赖服务端日期过滤。五分钟K线按结束时间解释，09:35确认后用09:45结束K线的开盘价模拟09:40入场。每笔独立1万元；佣金万三最低5元、双向过户费万分之0.1、卖出印花税万分之5、双向滑点各0.1%。重叠持仓未组成资金组合，平均单笔收益不是账户收益。'}
 def save():
  tmp=OUT.with_suffix('.tmp');tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2));tmp.replace(OUT)
 async def call(api,params):
  digest=hashlib.sha256(json.dumps([api,params],sort_keys=True).encode()).hexdigest();path=CACHE/(digest+'.json')
  if path.exists():r=json.loads(path.read_text())
  else:
   r=await client.call(api,params)
   if r.get('ok'):path.write_text(json.dumps(r,ensure_ascii=False))
  report['calls'].append({'api':api,'params':params,'ok':r.get('ok'),'code':r.get('code'),'cache_file':path.name});save()
  print(api,params,r.get('ok'),flush=True);return r.get('data') if r.get('ok') else None
 try:
  today=datetime.now(SH).date().isoformat();cal=await call('basic_trade_calendar',{'year':today[:4]}) or []
  sessions=sorted({d for x in cal if (d:=source_date(x)) and d<today});days=sessions[-(OPTIONS.sessions if OPTIONS else 5):];asof=sessions[-1];report.update(asof=asof,dates=days)
  for day in days:
   prev=sessions[sessions.index(day)-1];hot=set();sources=[];historical={}
   report['universe']=OPTIONS.universe if OPTIONS else 'hot'
   for api in ('stockpool_limit_up','stockpool_strong','lhb_daily'):
    data=await call(api,{'date' if api=='lhb_daily' else 'trade_date':prev});rs=dragon_records(data) if api=='lhb_daily' else records(data)
    dates={source_date(r.get('endDate') or r.get('time') or r.get('trade_date')) for r in rs}-{None}
    mismatch=bool(dates and dates!={prev})
    if not mismatch:hot.update(code_of(r) for r in rs if code_of(r))
    historical[api]={'status':'error' if data is None or mismatch else 'ready','payload':data}
    sources.append({'api':api,'date':prev,'count':len(rs),'status':'error' if data is None else 'mismatch' if mismatch else 'dated' if dates=={prev} else 'date_parameter_only'})
   auction=records(await call('auction_morning_grab_amount',{'tradeDate':day,'period':'0','type':'1'}))
   if OPTIONS and OPTIONS.universe=='close':
    from app.services.research import preparation_rows
    from app.services.paper_observer import close_picks
    selected=close_picks(preparation_rows(historical));hot={r['code'] for r in selected}
   picks=choose_candidates(auction,day,hot)
   if any(s['status'] in ('error','mismatch') for s in sources):picks=[]
   report['days'].append({'date':day,'previous_date':prev,'sources':sources,'auction_rows':len(auction),'picked':len(picks),'previous_pool_size':len(hot),'codes':[r['code'] for r in picks]});save()
   for row in picks:
    code=row['code'];compact=day.replace('-','');end=asof.replace('-','')
    minute=records(await call('kline_history',{'full_code':code,'interval':'5','cq':'n','st':compact+'093000','et':compact+'100000','lt':20}))
    # Every bar used for the decision must have ENDED by as_of; a bar that is
    # still forming (or that only exists because of a later repair) is dropped.
    from app.services.strict_replay import bar_ended
    minute=[b for b in minute if (t:=source_date(b.get('t'))) and bar_ended(t if len(t)>10 else t+' 09:35:00',as_of.isoformat(),5)]
    daily=records(await call('kline_history',{'full_code':code,'interval':'d','cq':'n','st':compact,'et':end,'lt':30}))
    limits=records(await call('kline_stop_price_history',{'full_code':code,'st':compact,'et':end,'lt':30}))
    result=evaluate(row,cal,minute,daily,limits,asof);report['trades'].append(result);save()
    report['trades'][-1]['decision_evidence']={'as_of':as_of.isoformat(),'entry_time':'09:40',
      'minute_bars_seen':len(minute),'max_minute_time':max((source_date(b.get('t')) for b in minute),default=None),
      'auction_fill':'未使用09:25竞价成交'}
  summaries=[]
  for hold in POLICY['holds']:
   paths=[p for t in report['trades'] for p in t['paths'] if p['hold']==hold];values=[p for p in paths if p['status']=='evaluated']
   summaries.append({'hold':hold,'counts':dict(Counter(p['status'] for p in paths)),'count':len(values),'mean_net_pct':round(sum(p['net_pct'] for p in values)/len(values),3) if values else None,'win_rate':round(sum(p['pnl']>0 for p in values)/len(values)*100,1) if values else None,'sample_pnl_sum':round(sum(p['pnl'] for p in values),2) if values else None})
  # Separate common cohort prevents choosing a horizon simply because more recent dates lack exits.
  common=[t for t in report['trades'] if len(t['paths'])==3 and all(p['status']=='evaluated' for p in t['paths'])]
  report['common_cohort']={'count':len(common),'means':{str(h):round(sum(next(p['net_pct'] for p in t['paths'] if p['hold']==h) for t in common)/len(common),3) if common else None for h in POLICY['holds']}}
  report.update(complete=True,comparisons=filter_comparisons(report['trades']),summary=summaries,entry_counts=dict(Counter(t['entry_status'] for t in report['trades'])));save()
 finally:await client.close()
if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--as-of',dest='as_of',required=False,default=None,help='决策时点(ISO)，缺失即拒绝运行');parser.add_argument('--sessions',type=int,default=5,choices=range(1,31));parser.add_argument('--universe',choices=['hot','close'],default='hot');OPTIONS=parser.parse_args()
 if OPTIONS.universe=='close':OUT=ROOT/'primary_replay.json'
 asyncio.run(main())
