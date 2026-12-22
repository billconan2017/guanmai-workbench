"""Pair exit comparisons, audit removed winners, and retain all four hypotheses."""
import sys,json,hashlib,random
from statistics import median
from pathlib import Path
from collections import Counter,defaultdict
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'));sys.path.insert(0,str(ROOT/'scripts'))
from app.services.evolved_research_v2 import VERSION,VARIANTS,select
from app.services.strategy_evidence import metrics
from expand_strategy_sample import calendar_read
POLICIES=('close1','close3','close5','tp3_sl5','tp5_sl5')

def interval(rows,policy):
 groups=defaultdict(list)
 for r in rows:groups[r['day']].append(r['paths'][policy]['net_pct'])
 ds=list(groups.values())
 if len(ds)<20:return None
 rng=random.Random(1010);samples=[]
 for _ in range(500):
  draw=[rng.choice(ds) for _ in ds];samples.append(sum(map(sum,draw))/sum(map(len,draw)))
 samples.sort();return [round(samples[12],3),round(samples[487],3)]

def summarize(rows,policy):
 complete=[r for r in rows if r['paths'][policy]['status']=='reference'];ps=[r['paths'][policy] for r in complete];values=[p['net_pct'] for p in ps];a=metrics(values);a.update(median_net_pct=round(median(values),3) if values else None,without_best_mean=round((sum(values)-max(values))/(len(values)-1),3) if len(values)>1 else None);return {'policy':policy,**a,'selected':len(rows),'entry_days':len({r['day'] for r in complete}),'unresolved':len(rows)-len(ps),'statuses':dict(Counter(r['paths'][policy]['status'] for r in rows)),'stress_mean':round(a['mean_net_pct']-.4,3) if a['count'] else None}

def main():
 fp=ROOT/'data/research/evolved_feature_cache.json';op=ROOT/'data/research/five_day_exits.json';f=json.loads(fp.read_bytes());o=json.loads(op.read_bytes())
 if f['source_sha256']!=o['source_sha256']:raise ValueError('Feature and outcome datasets refer to different source runs')
 calendar=calendar_read(ROOT/'data/research/trade_calendar_for_research.json');ix={d:i for i,d in enumerate(calendar)};future={(r['day'],r['code']):r for r in o['samples']}
 selections={k:select(f['rows'],k,calendar) for k in VARIANTS}
 for rs in selections.values():
  for r in rs:
   out=future.get((r['day'],r['code']),{})
   r['paths']={k:out.get('paths',{}).get(k,{'status':'missing_future'}) for k in POLICIES};r['window_end']=calendar[ix[r['day']]+5] if ix[r['day']]+5<len(calendar) else None
 splits=[]
 for start,end,label in [('2025-01-01','2025-06-30','训练：2025上半年'),('2025-07-01','2025-12-31','验证：2025下半年'),('2026-01-01','2026-06-30','留后：2026上半年')]:
  variants=[];base={ (r['day'],r['code']):r for r in selections['v1'] if start<=r['day']<=end and r['window_end'] and r['window_end']<=end}
  for key,rs in selections.items():
   segment=[r for r in rs if start<=r['day']<=end];cohort=[r for r in segment if r['window_end'] and r['window_end']<=end];common=[r for r in cohort if all(r['paths'][k]['status']=='reference' for k in POLICIES)]
   result=[summarize(common,p) for p in POLICIES]
   for a in result:a['day_interval']=interval(common,a['policy'])
   selected={(r['day'],r['code']):r for r in cohort};added=[r for k,r in selected.items() if k not in base];removed=[r for k,r in base.items() if k not in selected]
   variants.append({'variant':key,'label':VARIANTS[key],'selected':len(segment),'boundary_excluded':len(segment)-len(cohort),'common_count':len(common),'rows':result,'all_rows':[summarize(cohort,p) for p in POLICIES],'added_t5':summarize(added,'close5'),'removed_t5':summarize(removed,'close5')})
  splits.append({'label':label,'variants':variants})
 eligible=[]
 for v in splits[0]['variants']:
  for a in v['rows']:
   full=next(b for b in v['all_rows'] if b['policy']==a['policy'])
   if a['count']>=30 and a['entry_days']>=20 and a['stress_mean']>0 and a['profit_factor'] is not None and a['profit_factor']>=1.2 and a['day_interval'] and a['day_interval'][0]>0 and full['unresolved']<=full['selected']*.1:
    eligible.append({'variant':v['variant'],'policy':a['policy'],'mean':a['mean_net_pct']})
 chosen=max(eligible,key=lambda x:x['mean']) if eligible else None
 report={'version':VERSION,'generated_at':datetime.now().astimezone().isoformat(),'feature_sha256':hashlib.sha256(fp.read_bytes()).hexdigest(),'outcome_sha256':hashlib.sha256(op.read_bytes()).hexdigest(),'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'rule_sha256':hashlib.sha256((ROOT/'backend/app/services/evolved_research_v2.py').read_bytes()).hexdigest(),'counts':{k:len(v) for k,v in selections.items()},'splits':splits,'training_selection':chosen,'automatic_activation':False,'decision':'训练门槛未通过，保留v2为研究候选' if not chosen else '训练候选已锁定，仍待完整后续验证，不自动上线','selected':selections,
 'limitations':['只比较v1、不追价、取消均线硬门槛、两者结合四组；取消均线时同时移除其评分贡献，避免名义去掉实际仍使用。','同一方案的五种退出用完全相同样本，另列全部入选的缺失和受阻。不同选股方案样本仍不同，另列新增和剔除股票的T+5结果。','排序、每日3只、同题材2只及同股5交易日冷却固定，先选股再接未来收益，不用收益或未来可用性补位。','不追价表示09:41参考价≤首5分钟收盘，仍限制偏离≥−1%；只是历史参考价条件，未验证当时能成交。','所有历史曾被查看，仍非全新样本外；本轮不通过反复改阈值选出高收益。','成本0.4个百分点，压力0.8个百分点；日线双触发按止损优先，未做分钟成交验证。','按日重采样未校正全部跨日与多重比较偏差；共同样本排除受阻可能偏乐观，区间不代表未来保证。','训练至少30笔及20日、盈利因子≥1.2、加倍成本为正、重采样区间下端>0且未知≤10%，才选方案；样本不足不降门槛。']}
 out=ROOT/'data/research/evolved_v2.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));arc=out.parent/'evolved_v2_runs';arc.mkdir(exist_ok=True);(arc/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes());print(json.dumps({'counts':report['counts'],'training_selection':chosen,'splits':[{ 'label':s['label'],'variants':[{k:v[k] for k in ('variant','common_count','rows')} for v in s['variants']]} for s in splits]},ensure_ascii=False))
if __name__=='__main__':main()
