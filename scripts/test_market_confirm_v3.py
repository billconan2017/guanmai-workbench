"""Add actual prior-close breadth without fitting its thresholds on returns."""
import json,sys,hashlib
from pathlib import Path
from collections import defaultdict,Counter
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'));sys.path.insert(0,str(ROOT/'scripts'))
from app.services.market_confirm_research import VERSION,check,prior_market
from app.services.evolved_research import assess
from expand_strategy_sample import calendar_read
from test_evolved_v2 import POLICIES,summarize,interval
VARIANTS={'entry':'承接基准','entry_market':'承接＋市场广度','context':'承接＋题材','context_market':'承接＋题材＋市场广度'}

def pick(rows,variant,cal,breadth):
 groups=defaultdict(list);audit=Counter();idx={d:i for i,d in enumerate(cal)}
 for r in rows:
  a=assess(r['features'],'context' if variant.startswith('context') else 'entry_only')
  if not a['eligible']:audit['entry_or_context_rejected']+=1;continue
  market=prior_market(r['day'],cal,breadth);m=check(market)
  if variant.endswith('market') and m['state']!='confirmed':audit[m['reason']]+=1;continue
  f=r['features'];score=20*f['close_location']-abs(f['gap'])-max(f['chase'],0)*5
  groups[r['day']].append({**r,'score':score,'market':market})
 picked=[];last={}
 for day,rs in sorted(groups.items()):
  sectors=Counter();n=0
  for r in sorted(rs,key=lambda r:(-r['score'],r['code'])):
   if r['code'] in last and idx[day]-last[r['code']]<=5:audit['cooldown']+=1;continue
   sector=r['features'].get('theme') or '未知'
   if n>=3 or sectors[sector]>=2:audit['capacity']+=1;continue
   picked.append(r);last[r['code']]=idx[day];n+=1;sectors[sector]+=1
 return picked,dict(audit)

def main():
 fp=ROOT/'data/research/evolved_feature_cache.json';bp=ROOT/'data/research/daily_market_breadth.json';op=ROOT/'data/research/five_day_exits.json'
 f=json.loads(fp.read_bytes());b=json.loads(bp.read_bytes());o=json.loads(op.read_bytes())
 if f['source_sha256']!=o['source_sha256']:raise ValueError('Mixed source versions')
 cal=calendar_read(ROOT/'data/research/trade_calendar_for_research.json');idx={d:i for i,d in enumerate(cal)};outcomes={(r['day'],r['code']):r for r in o['samples']};selected={};audit={}
 for k in VARIANTS:
  rs,a=pick(f['rows'],k,cal,b['days']);selected[k]=rs;audit[k]=a
  for r in rs:
   out=outcomes.get((r['day'],r['code']),{});r['paths']={p:out.get('paths',{}).get(p,{'status':'missing_future'}) for p in POLICIES};r['window_end']=cal[idx[r['day']]+5] if idx[r['day']]+5<len(cal) else None
 splits=[]
 for start,end,label in [('2025-01-01','2025-06-30','训练：2025上半年'),('2025-07-01','2025-12-31','验证：2025下半年'),('2026-01-01','2026-06-30','留后：2026上半年')]:
  vs=[]
  for k,rs in selected.items():
   segment=[r for r in rs if start<=r['day']<=end];cohort=[r for r in segment if r['window_end'] and r['window_end']<=end];common=[r for r in cohort if all(r['paths'][p]['status']=='reference' for p in POLICIES)];summaries=[]
   for p in POLICIES:
    a=summarize(common,p);a['day_interval']=interval(common,p);summaries.append(a)
   grouped=[]
   for dimension in ('day','code','theme'):
    gs=defaultdict(list)
    for r in common:gs[r['features'].get('theme') if dimension=='theme' else r[dimension]].append(r['paths']['close5']['net_pct'])
    best=max(gs,key=lambda x:sum(gs[x]),default=None);others=[v for key,vals in gs.items() if key!=best for v in vals]
    grouped.append({'dimension':dimension,'best_group':best,'removed_count':len(gs[best]) if best is not None else 0,'remaining_mean':round(sum(others)/len(others),3) if others else None})
   vs.append({'variant':k,'label':VARIANTS[k],'selected':len(segment),'boundary_excluded':len(segment)-len(cohort),'common_count':len(common),'rows':summaries,'all_rows':[summarize(cohort,p) for p in POLICIES],'concentration_t5':grouped})
  splits.append({'label':label,'variants':vs})
 eligible=[]
 for v in splits[0]['variants']:
  if not v['variant'].endswith('market'):continue
  for a in v['rows']:
   if a['count']>=30 and a['entry_days']>=20 and a['stress_mean']>0 and a['median_net_pct']>0 and a['profit_factor'] is not None and a['profit_factor']>=1.2 and a['day_interval'] and a['day_interval'][0]>0:eligible.append({'variant':v['variant'],'policy':a['policy'],'mean':a['mean_net_pct']})
 chosen=max(eligible,key=lambda a:a['mean']) if eligible else None
 report={'version':VERSION,'generated_at':datetime.now().astimezone().isoformat(),'source_hashes':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (fp,bp,op)},'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'rule_sha256':hashlib.sha256((ROOT/'backend/app/services/market_confirm_research.py').read_bytes()).hexdigest(),'breadth_coverage':{'codes_read':b['codes_read'],'days':len(b['days']),'min_sample':min(d['sample'] for d in b['days'].values()),'max_sample':max(d['sample'] for d in b['days'].values()),'archive_errors':len(b['errors'])},'counts':{k:len(v) for k,v in selected.items()},'audit':audit,'splits':splits,'training_selection':chosen,'selected':selected,'automatic_activation':False,'decision':'尚无通过训练门槛的方案，继续研究' if not chosen else '训练方案已锁定；仍需后续验证，不自动上线',
 'rules':['在买入前一个交易日收盘计算：有效行情至少3000只，上涨家数≥45%，跌幅≥5%的股票占比<5%。','两组基准分别是温和承接和温和承接＋题材，各增加完全相同的市场广度门槛，其他条件不改。','四组统一按早盘承接与追价幅度排名，市场/均线不隐含进入排序；每日3只、同题材2只、同股5交易日冷却。','同一方案各退出用共同样本，另列所有入选结果；T+5再检验是否依赖单一日期、股票或题材。'],
 'limitations':['日线广度来自历史归档沪深股票集合，非官方当日证券全集，存在存续和缺档偏差；成交量为零、价格无效与冲突不计入。','只用前一交易日，不把入场日收盘广度用于早盘决策。档案不保证当时已获取，仍属历史价格研究。','所有历史此前均被查看，非新的独立样本外。阈值先固定，本轮未按结果反复修改。','四组各自排序后样本不同；剔除最佳日期/股票/题材只是敏感性分析，原收益仍保留全部共同样本。','日线退出同根双触发止损优先，缺分钟顺序；固定成本0.4个百分点，压力0.8个百分点，未验证可成交组合。','广度是盘后市场状态，并不能替代次日竞价和实时情绪；本轮没有修改线上交易许可或宣称稳定盈利。']}
 out=ROOT/'data/research/market_confirm_v3.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));arc=out.parent/'market_confirm_runs';arc.mkdir(exist_ok=True);(arc/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes());print(json.dumps({k:report[k] for k in ('breadth_coverage','counts','training_selection')},ensure_ascii=False))
if __name__=='__main__':main()
