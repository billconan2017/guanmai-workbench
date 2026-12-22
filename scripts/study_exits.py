"""Compare fixed T+1 exits and target/stop references on saved, unaltered entry rules."""
import os,sys,json,asyncio,hashlib
from pathlib import Path
from datetime import datetime
from collections import Counter
from dotenv import dotenv_values
ROOT=Path(__file__).resolve().parents[1]
os.environ.update({k:v for k,v in dotenv_values(Path.home()/'.config/guanmai/runtime.env').items() if v is not None})
sys.path.insert(0,str(ROOT/'backend'))
from app.liangmai.client import LiangmaiClient
from app.config import get_settings
from app.liangmai.parsing import records,source_date
from app.services.recent_replay import confirmation_gate,valid_bar
from app.services.exit_study import evaluate_exit,POLICIES
from app.services.data_evidence import SH
DATA=ROOT/'data/research';OUT=DATA/'exit_study.json';CACHE=DATA/'exit_evidence'
async def main():
 CACHE.mkdir(exist_ok=True);now=datetime.now(SH);today=now.date().isoformat()
 client=LiangmaiClient(get_settings().model_copy(update={'liangmai_max_attempts':1,'liangmai_safe_rate':30}));await client.connect()
 report={'generated_at':now.isoformat(),'policies':POLICIES,'samples':[],'summary':[],'complete':False,
 'note':'主策略历史重建沿用原5只观察池版本，不直接代表当前30只观察池v2。独立1万元费用后参考路径。T+1起可触发退出，同根止盈止损取止损优先并保留歧义；分钟OHLC不能证明逐笔可成交，不是收益承诺。主策略历史重建、对照重建及漏选假设分组，均不覆盖实时执行记录。'}
 def save():
  temp=OUT.with_suffix('.tmp');temp.write_text(json.dumps(report,ensure_ascii=False,indent=2));temp.replace(OUT)
 async def call(api,params):
  key=hashlib.sha256(json.dumps([api,params],sort_keys=True).encode()).hexdigest();path=CACHE/(key+'.json')
  if path.exists():r=json.loads(path.read_text())
  else:
   r=await client.call(api,params)
   if r.get('ok'):path.write_text(json.dumps(r,ensure_ascii=False))
  return r
 try:
  cal=(await call('basic_trade_calendar',{'year':today[:4]})).get('data') or []
  calendar=sorted({source_date(d) for d in cal if source_date(d)})
  asof=max(d for d in calendar if d<today or d==today and now.strftime('%H:%M')>='15:05');report['asof']=asof
  universe={};cached={}
  for filename,group in [('primary_replay.json','主策略历史重建'),('recent_replay.json','对照策略历史重建')]:
   source=json.loads((DATA/filename).read_text())
   for c in source['calls']:
    p=DATA/'recent_evidence'/c['cache_file']
    if p.exists():cached[(c['api'],json.dumps(c['params'],sort_keys=True))]=json.loads(p.read_text())
   for row in source['trades']:
    if row['entry_status'] not in ('unknown','simulated'):continue
    key=(row['signal_date'],row['code'])
    item=universe.setdefault(key,{'day':key[0],'code':key[1],'name':row['name'],'groups':[]})
    item['groups'].append(group)
  frozen=json.loads((DATA/'rejection_audit_20260918.json').read_text())
  for row in frozen['items']:
   if row['in_observation'] and row['gate']=='confirmed' and row['auction_reason']!=['竞价通过']:
    key=(frozen['day'],row['code']);universe.setdefault(key,{'day':key[0],'code':key[1],'name':row['name'],'groups':['冻结观察池漏选假设']})
  for item in universe.values():
   day=item['day'];code=item['code'];compact=day.replace('-','')
   params={'full_code':code,'interval':'5','cq':'n','st':compact+'093000','et':compact+'100000','lt':20}
   entry_packet=cached.get(('kline_history',json.dumps(params,sort_keys=True))) or await call('kline_history',params)
   entry_bars=records(entry_packet.get('data'));entry=next((b for b in entry_bars if b.get('t')==day+' 09:45:00'),None)
   if confirmation_gate(day,entry_bars)['state']!='confirmed' or not entry or not valid_bar(entry) or entry['h']==entry['l']:
    item['excluded']='入场承接或参考K线不满足';report['samples'].append(item);save();continue
   item['entry_price']=entry['o'];future=[d for d in calendar if d>day];end=min(asof,future[4]) if len(future)>=5 else asof
   daily=await call('kline_history',{'full_code':code,'interval':'d','cq':'n','st':compact,'et':end.replace('-',''),'lt':20})
   limit=await call('kline_stop_price_history',{'full_code':code,'st':compact,'et':end.replace('-',''),'lt':20})
   limits=[]
   for (api,params_json),packet in cached.items():
    if api=='kline_stop_price_history' and json.loads(params_json).get('full_code')==code:limits.extend(records(packet.get('data')))
   limits.extend(records(limit.get('data')))
   stop=next((b for b in reversed(limits) if source_date(b.get('t'))==day),None)
   if stop and not stop['l']<entry['o']<stop['h']:
    item['excluded']='参考买价触及当日涨跌停';report['samples'].append(item);save();continue
   minute=await call('kline_history',{'full_code':code,'interval':'5','cq':'n','st':future[0].replace('-','')+'093000','et':end.replace('-','')+'150000','lt':500}) if future and future[0]<=end else {'data':[]}
   item.update(entry_limit_present=stop is not None,daily=records(daily.get('data')),minutes=records(minute.get('data')),limits=limits)
   item['paths']=[dict(policy=p['id'],**evaluate_exit(day,entry['o'],calendar,item['daily'],item['minutes'],limits,asof,p)) for p in POLICIES]
   report['samples'].append(item);save();print(day,code,item['name'],Counter(p['status'] for p in item['paths']),flush=True)
  groups=sorted({g for x in report['samples'] for g in x['groups']})
  for group in groups:
   members=[x for x in report['samples'] if group in x['groups']]
   # A fixed five-session cohort removes differing maturity from the headline comparison.
   common=[x for x in members if len(x.get('paths',[]))==len(POLICIES) and all(p['status'] in ('reference','blocked') for p in x['paths'])]
   for policy in POLICIES:
    paths=[p for x in members for p in x.get('paths',[]) if p['policy']==policy['id']]
    common_paths=[p for x in common for p in x['paths'] if p['policy']==policy['id']]
    n=len(common_paths);values=[p['net_pct'] for p in common_paths if p['status']=='reference'];fully_priced=len(values)==n
    report['summary'].append({'group':group,'policy':policy['id'],'total':len(members),'statuses':dict(Counter(p['status'] for p in paths)),
      'common_count':n,'common_codes':[x['day']+':'+x['code'] for x in common],'priced_count':len(values),'blocked_count':sum(p['status']=='blocked' for p in common_paths),'reference_mean_net_pct':round(sum(values)/n,3) if n and fully_priced else None,
      'reference_positive_rate':round(sum(v>0 for v in values)/n*100,1) if n and fully_priced else None,'worst_reference_pct':min(values) if values else None,
      'ambiguous':sum(p.get('ambiguous',False) for p in common_paths),'missing_limit_checks':sum(not x['entry_limit_present'] or not next(p for p in x['paths'] if p['policy']==policy['id']).get('limit_data_present',False) for x in common)})
  report['complete']=True;save();print(OUT,flush=True)
 finally:await client.close()
if __name__=='__main__':asyncio.run(main())
