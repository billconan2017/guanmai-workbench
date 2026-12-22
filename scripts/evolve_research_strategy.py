"""Develop a fixed strategy and ablations; choose exit only on training, retain failed trials."""
import json,sys,sqlite3,csv,io,zipfile,hashlib
from pathlib import Path
from collections import Counter
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'));sys.path.insert(0,str(ROOT/'scripts'))
from app.services.evolved_research import VERSION,assess,select
from app.services.strategy_evidence import metrics
from expand_strategy_sample import calendar_read,good
from optimize_strategy_walkforward import tokens
from study_five_day_exits import evaluate
EXITS=[{'id':f'close{h}','hold':h,'target':None,'stop':None} for h in (1,3,5)]+[{'id':f'tp{t}_sl5','hold':5,'target':t,'stop':5} for t in (5,8)]
VARIANTS={'entry_only':'仅温和承接对照','context':'加入市场与题材','complete':'热点回踩承接v1'}

def main():
 sp=ROOT/'data/research/expanded_strategy_sample.json';raw=sp.read_bytes();source=json.loads(raw);calendar=calendar_read(ROOT/'data/research/trade_calendar_for_research.json');ix={d:i for i,d in enumerate(calendar)}
 counts=Counter(r['day'] for r in source['daily_trades']);sc=Counter((r['day'],t) for r in source['daily_trades'] for t in tokens(r.get('sector')))
 db=sqlite3.connect((Path.home()/'.local/share/guanmai/warehouse/daily_unified.sqlite3').as_uri()+'?mode=ro',uri=True);qcache={}
 z=zipfile.ZipFile('/srv/guanmai/market/stock/A股数据_zip/daily.zip');members={n.split('_')[0]:n for n in z.namelist()};dcache={}
 def daily(code):
  if code not in dcache:
   ds={}
   if code in members:
    try:
     with z.open(members[code]) as f:
      for r in csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig')):
       d=r['日期']
       if not '2025-01-01'<=d<='2026-06-30':continue
       try:
        b={k:float(r[v]) for k,v in [('o','开盘'),('h','最高'),('l','最低'),('c','收盘')]};b.update(v=float(r.get('成交量') or 0),day=d,pc=round(b['c']-float(r['涨跌额']),4));ds[d]=b
       except (ValueError,TypeError):continue
    except (zipfile.BadZipFile,UnicodeError,OSError):pass
   dcache[code]=ds
  return dcache[code]
 rows=[]
 for r in source['minute_trades']:
  if r['state']!='reconstructed' or r['day']>'2026-06-30':continue
  code=r['code'];day=r['day'];sig=r['signal_day'];prev=calendar[ix[sig]-1] if ix[sig] else None
  themes=tokens(r.get('sector'));theme=max(sorted(themes),key=lambda t:sc[(sig,t)],default=None);n=sc[(sig,theme)] if theme else 0
  if code not in qcache:
   p=db.execute("SELECT payload FROM series WHERE code=? AND adjustment='f'",(code,)).fetchone();qcache[code]={b['t']:b for b in json.loads(p[0])} if p else {}
  needed=calendar[max(0,ix[sig]-24):ix[sig]+1];history=[qcache[code].get(d) for d in needed];trend=None;bias=None
  if len(history)==25 and all(good(b) for b in history):
   ma=sum(b['c'] for b in history[-20:])/20;old=sum(b['c'] for b in history[:20])/20;trend=ma>old and history[-1]['c']>=ma;bias=(history[-1]['c']/ma-1)*100
  ds=daily(code);b=ds.get(day);f=r['features'];pc=b.get('pc') if b else None
  features={**f,'gap':(b['o']/pc-1)*100 if pc and pc>0 else None,'chase':(r['entry_price']/f['close']-1)*100 if f.get('close') else None,'sector_count':n,'sector_delta':n-sc[(prev,theme)] if theme and prev in counts else None,'market_ratio':counts[sig]/counts[prev] if prev in counts else None,'trend_ok':trend,'bias':bias,'theme':theme,'positive_lhb':r['positive_lhb']}
  rows.append({'day':day,'code':code,'name':r['name'],'entry_price':r['entry_price'],'features':features})
 feature_cache=ROOT/'data/research/evolved_feature_cache.json'
 feature_cache.write_text(json.dumps({'source_sha256':hashlib.sha256(raw).hexdigest(),'rows':rows},ensure_ascii=False))
 db.close();z.close();selected={k:select(rows,k,calendar) for k in VARIANTS}
 # Outcomes are attached only AFTER selection; missing futures cannot cause replacements.
 for rs in selected.values():
  for r in rs:
   ds=daily(r['code']);days=calendar[ix[r['day']]+1:ix[r['day']]+6];bs=[ds.get(d) for d in days];prev=ds.get(r['day']);state=None
   if len(days)!=5 or days[-1]>'2026-06-30':state='window_incomplete'
   elif not good(prev) or not all(good(b) for b in bs):state='missing_daily'
   else:
    for b in bs:
     if b.get('pc') is None or abs(b['pc']-prev['c'])>.021:state='adjustment_gap';break
     prev=b
   r['window_end']=days[-1] if days else None;r['paths']={p['id']:{'status':state} if state else evaluate(r['entry_price'],bs,p,r['code']) for p in EXITS}
 def summary(rs,p):
  ps=[r['paths'][p] for r in rs];valid=[v for v in ps if v['status']=='reference'];a=metrics([v['net_pct'] for v in valid]);a.update(policy=p,selected=len(rs),unresolved=len(ps)-len(valid),entry_days=len({r['day'] for r in rs if r['paths'][p]['status']=='reference'}),statuses=dict(Counter(v['status'] for v in ps)),cost_double_mean=round(a['mean_net_pct']-.4,3) if a['mean_net_pct'] is not None else None,ambiguous=sum(v.get('ambiguous',False) for v in valid));return a
 splits=[]
 for start,end,label in [('2025-01-01','2025-06-30','训练：2025上半年'),('2025-07-01','2025-12-31','验证：2025下半年'),('2026-01-01','2026-06-30','留后：2026上半年')]:
  comparisons=[]
  for k,rs in selected.items():
   segment=[r for r in rs if start<=r['day']<=end];cohort=[r for r in segment if r['window_end'] and r['window_end']<=end]
   comparisons.append({'variant':k,'label':VARIANTS[k],'selected':len(segment),'boundary_excluded':len(segment)-len(cohort),'rows':[summary(cohort,p['id']) for p in EXITS]})
  splits.append({'label':label,'comparisons':comparisons})
 train=splits[0]['comparisons'][-1]['rows'];eligible=[a for a in train if a['count']>=30 and a['entry_days']>=20 and a['cost_double_mean'] is not None and a['cost_double_mean']>0 and a['profit_factor'] is not None and a['profit_factor']>=1.2 and a['unresolved']<=a['selected']*.1]
 chosen=max(eligible,key=lambda a:a['mean_net_pct'])['policy'] if eligible else None
 frozen_tests=[next(a for a in s['comparisons'][-1]['rows'] if a['policy']==chosen) for s in splits[1:]] if chosen else []
 rejection=Counter(reason for r in rows for reason in assess(r['features'])['reasons'])
 report={'version':VERSION,'generated_at':datetime.now().astimezone().isoformat(),'source_sha256':hashlib.sha256(raw).hexdigest(),'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'rule_sha256':hashlib.sha256((ROOT/'backend/app/services/evolved_research.py').read_bytes()).hexdigest(),'universe':len(rows),'selected_counts':{k:len(v) for k,v in selected.items()},'splits':splits,'training_exit':chosen,'frozen_tests':frozen_tests,'rejections':dict(rejection),'selected':selected,'automatic_activation':False,'decision':'独立研究候选，未达到升级证据要求；不修改线上买卖权限',
 'rules':['前晚涨停家数至少为前日80%；题材至少3只涨停且家数不减少。','信号日前20日均线上行、价格在其上方且偏离不超过20%。','开盘跳空−2%至4%；首5分钟涨0.2%至2.5%，收盘处于振幅上半区；09:41参考价距首5分钟收盘±1%。','题材聚集、延续、趋势、承接、龙虎榜辅助打分；每天最多3只、同题材最多2只，同股5交易日不重复入选。','先按当时特征选股，再接未来结果；不因缺失或亏损换股。只从训练段选择五种退出之一。'],
 'limitations':['这是新固定假设与两组拆分对照，未反复搜索阈值直到历史转正。','股票池来自每日按板块固定抽样的历史涨停候选，不是完整市场选股；多数历史曾被查看，留后段不是新的独立样本外。','价格使用09:41标签分钟开盘参考，追价条件为该参考时点假设，未验证可实时成交或竞价金额。','市场和题材是历史涨停档案代理；缺完整实时广度、炸板率、资金及当时可获得时间。','均线用当前统一前复权版本，仅截取信号日以前25个交易日；复权与存续偏差仍存在。','退出沿用日线止盈止损保守近似，同日双触发止损优先；成本0.4个百分点，0.8个百分点压力测试，不是逐笔成交。','各规则所有入选及未知状态保留；样本不足不提升胜率结论，边界按统一5交易日清除。','单笔均值不等于组合收益；无真实持仓账本和回撤验证，不保证80%胜率或持续盈利。']}
 out=ROOT/'data/research/evolved_research.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));archive=out.parent/'evolved_runs';archive.mkdir(exist_ok=True);(archive/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes());print(json.dumps({k:report[k] for k in ('universe','selected_counts','training_exit','splits')},ensure_ascii=False))
if __name__=='__main__':main()
