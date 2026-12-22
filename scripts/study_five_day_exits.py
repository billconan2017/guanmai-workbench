"""Five sellable sessions: fixed exits and predeclared daily-bar barrier hypotheses."""
import sys,json,csv,io,zipfile,hashlib
from pathlib import Path
from datetime import datetime
from collections import Counter
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'));sys.path.insert(0,str(ROOT/'scripts'))
from expand_strategy_sample import calendar_read,good
from app.services.strategy_evidence import metrics
VERSION='five-sellable-days-v2'
POLICIES=[{'id':f'close{h}','hold':h,'target':None,'stop':None} for h in range(1,6)]+[{'id':f'tp{tp}_sl{sl}','hold':5,'target':tp,'stop':sl} for tp in (1,3,5) for sl in (3,5,8)]

def evaluate(entry,rows,policy,code):
 target=round(entry*(1+policy['target']/100),2) if policy['target'] is not None else None
 stop=round(entry*(1-policy['stop']/100),2) if policy['stop'] is not None else None
 for i,b in enumerate(rows[:policy['hold']],1):
  price=None;reason=None;ambiguous=False
  if stop is not None:
   if b['o']<=stop:price=b['o'];reason='gap_stop'
   elif b['o']>=target:price=target;reason='target'
   elif b['l']<=stop:
    price=stop;reason='stop';ambiguous=b['h']>=target
   elif b['h']>=target:price=target;reason='target'
  if price is None and i==policy['hold']:price=b['c'];reason='deadline'
  if price is None:continue
  floor=.805 if code.startswith(('300','301','688')) else .905
  if (b['h']==b['l'] and (b['c']<=b['pc'] or not b.get('v',0)>0)) or price<=b['pc']*floor:return {'status':'blocked_proxy','held':i,'reason':reason,'ambiguous':ambiguous}
  return {'status':'reference','held':i,'exit_day':b['day'],'exit_price':price,'reason':reason,'ambiguous':ambiguous,'net_pct':round((price/entry-1)*100-.4,4)}
 return {'status':'pending'}

def summarize(samples,policy):
 paths=[s['paths'][policy] for s in samples];valid=[p for p in paths if p['status']=='reference']
 return {'policy':policy,**metrics([p['net_pct'] for p in valid]),'signals':len(samples),'statuses':dict(Counter(p['status'] for p in paths)),'ambiguous':sum(p.get('ambiguous',False) for p in paths),'mean_held':round(sum(p['held'] for p in valid)/len(valid),2) if valid else None,'cost_double_mean':round(sum(p['net_pct'] for p in valid)/len(valid)-.4,4) if valid else None}

def main():
 path=ROOT/'data/research/expanded_strategy_sample.json';raw=path.read_bytes();source=json.loads(raw);calendar=calendar_read(ROOT/'data/research/trade_calendar_for_research.json');ix={d:i for i,d in enumerate(calendar)}
 z=zipfile.ZipFile('/srv/guanmai/market/stock/A股数据_zip/daily.zip');members={n.split('_')[0]:n for n in z.namelist()};cache={}
 def daily(code):
  if code in cache:return cache[code]
  ds={}
  if code in members:
   try:
    with z.open(members[code]) as f:
     for r in csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig')):
      day=r['日期']
      if not '2025-01-01'<=day<='2026-06-30':continue
      try:
       b={k:float(r[v]) for k,v in [('o','开盘'),('c','收盘'),('h','最高'),('l','最低')]};b.update(v=float(r.get('成交量') or 0),day=day,pc=round(b['c']-float(r['涨跌额']),4));ds[day]=b
      except (ValueError,TypeError):continue
   except (zipfile.BadZipFile,UnicodeError,OSError):pass
  cache[code]=ds;return ds
 samples=[]
 for r in source['minute_trades']:
  if r['state']!='reconstructed' or r['features']['gate']!='confirmed' or r['day']>'2026-06-30':continue
  d=r['day'];code=r['code'];entry=r['entry_price'];ds=daily(code);days=calendar[ix[d]+1:ix[d]+6];bs=[ds.get(t) for t in days];prev=ds.get(d);state=None
  if len(days)!=5 or days[-1]>'2026-06-30':state='window_incomplete'
  elif not good(prev) or not all(good(b) for b in bs):state='missing_daily'
  else:
   for b in bs:
    if b.get('pc') is None or abs(b['pc']-prev['c'])>.021:state='adjustment_gap';break
    prev=b
  paths={p['id']:{'status':state} if state else evaluate(entry,bs,p,code) for p in POLICIES}
  curve=[] if state else [{'day':b['day'],'held':i,'open_net_pct':round((b['o']/entry-1)*100-.4,4),'close_net_pct':round((b['c']/entry-1)*100-.4,4),'high_net_pct':round((b['h']/entry-1)*100-.4,4),'low_net_pct':round((b['l']/entry-1)*100-.4,4)} for i,b in enumerate(bs,1)]
  samples.append({'day':d,'code':code,'name':r['name'],'entry_price':entry,'window_end':days[-1] if days else None,'window_status':state or 'complete','curve':curve,'paths':paths})
 z.close();splits=[]
 for start,end,label in [('2025-01-01','2025-06-30','训练：2025上半年'),('2025-07-01','2025-12-31','留后：2025下半年'),('2026-01-01','2026-06-30','留后：2026上半年')]:
  candidates=[s for s in samples if start<=s['day']<=end];cohort=[s for s in candidates if s['window_status']=='complete' and s['window_end']<=end]
  common=[s for s in cohort if all(p['status']=='reference' for p in s['paths'].values())]
  curve=[{'held':h,**metrics([s['curve'][h-1]['close_net_pct'] for s in common]),'ever_positive_high_rate':round(100*sum(max(c['high_net_pct'] for c in s['curve'][:h])>0 for s in common)/len(common),2) if common else None} for h in range(1,6)]
  comparisons=[summarize(common,p['id']) for p in POLICIES]
  splits.append({'label':label,'start':start,'end':end,'signals':len(candidates),'complete_windows':len(cohort),'common_count':len(common),'window_states':dict(Counter(s['window_status'] for s in candidates)),'rows':comparisons,'curve':curve,'all_statuses':{p['id']:summarize(cohort,p['id'])['statuses'] for p in POLICIES},'boundary_excluded':sum(s['window_status']=='complete' and s['window_end']>end for s in candidates)})
 # Selection is restricted to training; later results never choose another winner.
 qualified=[a for a in splits[0]['rows'] if a['count']>=100 and a['mean_net_pct']>0 and a['profit_factor'] is not None and a['profit_factor']>=1.2 and a['cost_double_mean']>0]
 selected=max(qualified,key=lambda a:(a['mean_net_pct'],a['win_rate'],a['policy']))['policy'] if qualified else None
 tests=[next(a for a in s['rows'] if a['policy']==selected) for s in splits[1:]] if selected else []
 passed=bool(tests) and all(a['count']>=100 and a['win_rate']>=80 and a['cost_double_mean']>0 and a['profit_factor']>=1.2 for a in tests)
 report={'version':VERSION,'generated_at':datetime.now().astimezone().isoformat(),'source_sha256':hashlib.sha256(raw).hexdigest(),'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'sample_count':len(samples),'policies':POLICIES,'splits':splits,'training_selected':selected,'selected_tests':tests,'target_win_rate':80,'target_passed':passed,'automatic_activation':False,'samples':samples,'limitations':['买入日不允许卖出；只查看之后第1—5个交易日。与之前下一日开盘退出的口径不同，不能混算。','固定退出和止盈止损均为预先列出的假设，共14种；止盈1/3/5%、止损3/5/8%，第5日收盘兜底。','日线不知道同日高低先后：止盈止损同日触及按止损优先并标记歧义。开盘跳过止损按开盘参考；开盘超过止盈只取目标价。尚需分钟级复核，不是实际成交。','单价上涨且有成交量的卖出日不再一律判受阻，仍只是有成交证据的价格参考；单价下跌或缺成交量仍标受阻。','五日内最高价曾盈利只是事后上限描述，不代表能卖在最高点，更不能当作策略成功率。','全部对照使用完整五日、同时间段且14种方案可核验的共同样本；受阻排除可能偏乐观，状态另列，未按零收益。','只在2025上半年训练段选方案，其他段只检验；所有历史已查看，不是全新独立样本外。80%只是目标，未通过不修改线上规则。','固定往返成本0.4个百分点，增加到0.8个百分点做压力对照；未建可成交组合，不声称资金回报或组合回撤。','热点退出此前研究单独保留，入场样本相同但成交时刻不同，不以不同样本均值直接挑优。']}
 out=ROOT/'data/research/five_day_exits.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));archive=out.parent/'five_day_runs';archive.mkdir(exist_ok=True);(archive/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes());print(json.dumps({'selected':selected,'target_passed':passed,'splits':[{k:s[k] for k in ('label','signals','common_count','rows','curve')} for s in splits]},ensure_ascii=False),flush=True)
if __name__=='__main__':main()
