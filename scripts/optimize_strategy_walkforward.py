"""Frozen, bounded walk-forward research; never changes live execution rules."""
import json,sys,hashlib,random,re
from pathlib import Path
from datetime import datetime
from collections import Counter,defaultdict
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'))
from app.services.strategy_evidence import metrics
VERSION='loss-review-walkforward-v1'
# Freeze the search space before reading results. No repeated search until historical profit appears.
POLICIES=[('baseline',{}),('surge3',{'body':3}),('surge2',{'body':2}),('close70',{'clv':.7}),
 ('lowboard',{'height':True}),('lhb',{'lhb':True}),('sector',{'sector':True}),('heat',{'heat':True}),
 ('surge3_lowboard',{'body':3,'height':True}),('surge3_lhb',{'body':3,'lhb':True}),
 ('surge3_sector',{'body':3,'sector':True}),('composite',{'body':3,'height':True,'sector':True,'heat':True})]
HOLDS=(1,3,5)
FOLDS=[('2025Q3','2025-01-01','2025-07-01','2025-09-30'),('2025Q4','2025-04-01','2025-10-01','2025-12-31'),('2026Q1','2025-07-01','2026-01-01','2026-03-31'),('2026Q2','2025-10-01','2026-04-01','2026-06-30')]
LABELS={'baseline':'首5分钟收阳','surge3':'收阳＋涨幅≤3%','surge2':'收阳＋涨幅≤2%','close70':'收阳＋收盘位置≥70%','lowboard':'收阳＋首二板','lhb':'收阳＋龙虎榜净买入','sector':'收阳＋板块至少3只涨停','heat':'收阳＋涨停家数不减','surge3_lowboard':'温和承接＋首二板','surge3_lhb':'温和承接＋龙虎榜','surge3_sector':'温和承接＋板块聚集','composite':'温和承接＋首二板＋板块＋热度'}

def tokens(s):return {x.strip() for x in re.split('[、,，;/；|]',s or '') if x.strip() and x.strip()!='未知'}
def prepare(source,calendar):
 pool=source['daily_trades'];lookup={(r['day'],r['code']):r for r in pool};counts=Counter(r['day'] for r in pool);sectors=Counter((r['day'],s) for r in pool for s in tokens(r.get('sector')));index={d:i for i,d in enumerate(calendar)}
 rows=[]
 for r in source['minute_trades']:
  if r['state']!='reconstructed':continue
  p=lookup[(r['signal_day'],r['code'])];i=index[r['signal_day']];prev=calendar[i-1] if i else None
  try:height=int(p.get('height') or 0)
  except (TypeError,ValueError):height=0
  rows.append({**r,'height':height,'sector_count':max((sectors[(r['signal_day'],s)] for s in tokens(r.get('sector'))),default=0),'heat_nonshrinking':counts[r['signal_day']]>=counts[prev] if prev in counts else None,
   'exit_dates':{str(h):calendar[index[r['day']]+h] if index[r['day']]+h<len(calendar) else None for h in HOLDS}})
 return rows

def accepts(r,rule):
 f=r['features'];cfg=dict(POLICIES)[rule]
 return bool(f.get('gate')=='confirmed' and ('body' not in cfg or f['body_pct']<=cfg['body']) and ('clv' not in cfg or f.get('close_location',0)>=cfg['clv']) and (not cfg.get('height') or r['height'] in (1,2)) and (not cfg.get('lhb') or r['positive_lhb']) and (not cfg.get('sector') or r['sector_count']>=3) and (not cfg.get('heat') or r['heat_nonshrinking'] is True))

def evaluate(rows,rule,hold):
 selected=[r for r in rows if accepts(r,rule)];valid=[r for r in selected if r['paths'][str(hold)]['status']=='reference'];values=[r['paths'][str(hold)]['net_pct'] for r in valid]
 unresolved=len(selected)-len(valid)
 return {'rule':rule,'label':LABELS[rule],'hold':hold,'selected':len(selected),'entry_days':len({r['day'] for r in valid}),**metrics(values),'statuses':dict(Counter(r['paths'][str(hold)]['status'] for r in selected)),
 'unresolved':unresolved,'stress_cost_mean':round(sum(values)/len(values)-.4,3) if values else None,
 'unresolved_minus20_scenario':round((sum(values)-20*unresolved)/len(selected),3) if selected else None}

def train_rows(rows,start,end,hold):
 # Every training label must have matured strictly before the validation starts.
 return [r for r in rows if start<=r['day']<end and r['exit_dates'][str(hold)] and r['exit_dates'][str(hold)]<end]

def select_rule(rows,start,end):
 results=[]
 for rule,_ in POLICIES:
  for hold in HOLDS:
   train=train_rows(rows,start,end,hold);a=evaluate(train,rule,hold);dates=sorted({r['day'] for r in train});cut=dates[len(dates)//2] if dates else end
   early=evaluate([r for r in train if r['day']<cut],rule,hold);late=evaluate([r for r in train if r['day']>=cut],rule,hold)
   reasons=[]
   if a['count']<80 or a['entry_days']<30:reasons.append('训练样本不足80笔或30日')
   if a['profit_factor'] is None or a['profit_factor']<1.1:reasons.append('盈利因子不足1.1')
   if a['stress_cost_mean'] is None or a['stress_cost_mean']<=0:reasons.append('成本加倍后均值非正')
   if a['selected']==0 or a['unresolved']/a['selected']>.1:reasons.append('未核验占比超过10%')
   if any(b['count']<20 or b['mean_net_pct'] is None or b['mean_net_pct']<=0 for b in (early,late)):reasons.append('训练前后半段未同时正收益且各20笔')
   a.update(eligible=not reasons,reasons=reasons,early=early,late=late,score=min(early['mean_net_pct'] if early['mean_net_pct'] is not None else -999,late['mean_net_pct'] if late['mean_net_pct'] is not None else -999));results.append(a)
 eligible=[a for a in results if a['eligible']]
 best=max(eligible,key=lambda a:(a['score'],a['count'],-a['hold'],a['rule'])) if eligible else None
 return best,results

def day_bootstrap(rows,rule,hold):
 groups=defaultdict(list)
 for r in rows:
  p=r['paths'][str(hold)]
  if accepts(r,rule) and p['status']=='reference':groups[r['day']].append(p['net_pct'])
 ds=list(groups.values())
 if len(ds)<20:return None
 rng=random.Random(710);means=[]
 for _ in range(500):
  sample=[rng.choice(ds) for _ in ds];means.append(sum(map(sum,sample))/sum(map(len,sample)))
 means.sort();return [round(means[12],3),round(means[487],3)]

def validation_reasons(a):
 if not a:return ['无训练合格方案']
 reasons=[]
 if a['count']<80 or a['entry_days']<30:reasons.append('后续样本不足80笔或30日')
 if a['mean_net_pct'] is None or a['mean_net_pct']<=0:reasons.append('后续平均净变化非正')
 if a['stress_cost_mean'] is None or a['stress_cost_mean']<=0:reasons.append('后续成本加倍后非正')
 if a['profit_factor'] is None or a['profit_factor']<1.1:reasons.append('后续盈利因子不足1.1')
 if not a.get('day_block_interval') or a['day_block_interval'][0]<=0:reasons.append('按日重采样区间未高于零')
 if a['selected']==0 or a['unresolved']/a['selected']>.1:reasons.append('后续未核验占比超过10%')
 return reasons

def main():
 path=ROOT/'data/research/expanded_strategy_sample.json';raw=path.read_bytes();source=json.loads(raw);cal=json.loads((ROOT/'data/research/trade_calendar_for_research.json').read_text());cal=[x for xs in cal for x in xs] if isinstance(cal[0],list) else cal;cal=sorted(set(d if '-' in d else d[:4]+'-'+d[4:6]+'-'+d[6:8] for d in cal));rows=prepare(source,cal)
 folds=[];all_tests=[]
 for name,start,test_start,test_end in FOLDS:
  best,training=select_rule(rows,start,test_start);test=[r for r in rows if test_start<=r['day']<=test_end and r['exit_dates']['5'] and r['exit_dates']['5']<=test_end]
  # Fixed common calendar maturity at the fold boundary, independent of outcomes.
  comparisons=[evaluate(test,rule,h) for rule,_ in POLICIES for h in HOLDS]
  for a in comparisons:a['fold']=name
  all_tests.extend(comparisons)
  chosen=evaluate(test,best['rule'],best['hold']) if best else None
  if chosen:chosen['day_block_interval']=day_bootstrap(test,best['rule'],best['hold'])
  folds.append({'name':name,'train_start':start,'train_end_exclusive':test_start,'test_start':test_start,'test_end':test_end,'selected':chosen,'baseline_t1':evaluate(test,'baseline',1),'baseline_same_hold':evaluate(test,'baseline',best['hold']) if best else None,'validation_reasons':validation_reasons(chosen),'training_selection':best,'training':training,'comparison':comparisons,'decision':'研究候选进入后续段检验' if best else '无训练合格方案，研究决策为空仓','calendar_purged':sum(test_start<=r['day']<=test_end for r in rows)-len(test)})
 # Diagnostics are confined to first training half-year; no retrospective future selection.
 diagrows=train_rows(rows,'2025-01-01','2025-07-01',1);diagnostics=[]
 groups={'board':lambda r:r['board'],'body':lambda r:'≤2%' if r['features'].get('body_pct',0)<=2 else '2%—3%' if r['features'].get('body_pct',0)<=3 else '>3%', 'lhb':lambda r:'净买入为正' if r['positive_lhb'] else '未确认净买入为正','height':lambda r:'首二板' if r['height'] in (1,2) else '三板及以上' if r['height']>=3 else '未知','sector':lambda r:'同题材≥3只' if r['sector_count']>=3 else '同题材不足3只/未知','heat':lambda r:'不减' if r['heat_nonshrinking'] is True else '减少' if r['heat_nonshrinking'] is False else '缺失'}
 for dimension,fn in groups.items():
  bins=defaultdict(list)
  for r in diagrows:bins[fn(r)].append(r)
  for label,rs in bins.items():diagnostics.append({'dimension':dimension,'group':label,**evaluate(rs,'baseline',1)})
 fixed=[]
 for rule,_ in POLICIES:
  for h in HOLDS:
   entries=[a for a in all_tests if a['rule']==rule and a['hold']==h]
   fixed.append({'rule':rule,'label':LABELS[rule],'hold':h,'folds':entries,'positive_folds':sum(a['mean_net_pct'] is not None and a['mean_net_pct']>0 for a in entries),'count':sum(a['count'] for a in entries),'mean_net_pct':round(sum((a['mean_net_pct'] or 0)*a['count'] for a in entries)/sum(a['count'] for a in entries),3) if sum(a['count'] for a in entries) else None})
 report={'version':VERSION,'generated_at':datetime.now().astimezone().isoformat(),'source_sha256':hashlib.sha256(raw).hexdigest(),'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'source_coverage':source['coverage'],'decision':'本轮未证明稳定盈利，候选不升级线上规则','validation_passed_folds':sum(not f['validation_reasons'] for f in folds),'policies':[{ 'rule':k,'label':LABELS[k],'conditions':v} for k,v in POLICIES],'search_count':len(POLICIES)*len(HOLDS),'folds':folds,'fixed_comparison':fixed,'diagnostics':diagnostics,'automatic_activation':False,'stable_profit_proven':False,
 'limitations':['仅历史研究：所有历史曾被查看，滚动留后检验不等于全新独立样本外或未来盈利保证。','训练6个月、后续季度检验；按未来退出日清除跨训练边界标签，验证段末统一清除5交易日。只试预先固定12种规则×3种持有期。','板块为信号日档案题材文本分拆计数，非标准化行业成分；涨停家数是不完整档案的热度代理，缺前交易日不通过，不能替代全市场情绪。','沿用历史重建分钟与日线的价格参考，未验证真实竞价金额、整手与成交；缺失/受阻样本仍保留。','未核验样本按−20%计入仅为敏感性情景，不是真实损失或最坏下界；成本加倍也不能模拟所有冲击成本。','按日分组自助区间仅对合格候选计算，未解决跨日同股相关和全部多重检验偏差。','均值是逐笔价格变化，不是资金收益率；没有完整可成交持仓账本，不能声称组合回撤或稳定盈利。','若无训练方案合格，则记录研究空仓；不通过事后挑验证最高分来替换规则，不改变线上买入权限。']}
 out=ROOT/'data/research/strategy_walkforward.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));archive=out.parent/'walkforward_runs';archive.mkdir(exist_ok=True);(archive/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes())
 print(json.dumps([{'fold':f['name'],'selected':f['selected'],'training_eligible':sum(a['eligible'] for a in f['training'])} for f in folds],ensure_ascii=False,indent=2))
if __name__=='__main__':main()
