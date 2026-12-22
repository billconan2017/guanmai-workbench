"""Matched entry date bounds; extended fixed holds and causal next-close exits."""
import json,hashlib
from datetime import datetime
from pathlib import Path
from study_portfolio_v4 import load_inputs,ROOT
from app.services.portfolio_research import simulate
from app.services.monthly_research import monthly
CASES=[(f'fixed{h}',h,None) for h in (1,2,3,5,7,10,15)]+[('ma5',15,'ma5'),('ma5_trail8',15,'ma5_trail8')]

def main():
 source,raw,_,bars,errors,cal=load_inputs();rows=[]
 # Entry family fixed to the prior study's context family; no new entry fitting.
 for key,hold,rule in CASES:
  segments=[]
  for start,end,label in [('2025-01-01','2025-06-30','训练'),('2025-07-01','2025-12-31','验证'),('2026-01-01','2026-06-30','留后'),('2025-01-01','2026-06-30','连续18个月')]:
   days=[d for d in cal if start<=d<=end];last=days[-16]
   candidates=[r for r in raw['selected']['context'] if start<=r['day']<=last]
   normal=simulate(candidates,bars,cal,start,end,hold,exit_rule=rule);stress=simulate(candidates,bars,cal,start,end,hold,.002,exit_rule=rule)
   ts=normal['trades'];normal['mean_hold']=round(sum(t['held'] for t in ts)/len(ts),2) if ts else None
   normal['over5']=sum(t['held']>5 for t in ts)
   normal['without_best_pnl_pct']=round((sum(t['pnl'] for t in ts)-max((t['pnl'] for t in ts),default=0))/1000,3)
   segments.append(dict(label=label,entry_cutoff=last,candidates=len(candidates),normal=normal,stress=stress,months=monthly(normal)))
  rows.append(dict(key=key,label=f'固定第{hold}日收盘' if not rule else 'MA5转弱退出'+('＋回撤8%' if rule.endswith('trail8') else ''),segments=segments))
 eligible=[r for r in rows if all(r['segments'][0][m]['complete'] for m in ('normal','stress')) and r['segments'][0]['normal']['closed']>=30 and r['segments'][0]['normal']['entry_days']>=20 and r['segments'][0]['stress']['return_pct']>0 and r['segments'][0]['stress']['max_drawdown_pct']>=-10]
 chosen=max(eligible,key=lambda r:r['segments'][0]['stress']['return_pct'])['key'] if eligible else None
 report=dict(version='extended-holds-v6',generated_at=datetime.now().astimezone().isoformat(),training_selection=chosen,automatic_activation=False,rows=rows,archive_errors=errors,source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),code_sha256={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (Path(__file__),ROOT/'backend/app/services/portfolio_research.py')},rules=['固定前轮承接＋题材入场族，比较1/2/3/5/7/10/15日；不是重新挑选最有利的入场股票。','每区间所有方案统一停止新增于末日之前15个交易日，避免长持有方案独自剔除区间末尾。资金占用仍可能让实际成交不同。','动态规则：最早买入当日收盘检查亏损5%；从买入后第2交易日收盘检查跌破5日均线，可选增加从持有期最高收盘价回撤8%。信号下一交易日收盘退出，最长15交易日，受阻顺延。','均线按截至当日的5个交易日原始收盘计算；持仓期间复权断点或缺行情保留未决，不伪造成交。均线缺失触发下一日退出而非默认强势。','延用10万元、5持仓、单只上限2万元/20%净值、费用和滑点。日线无法验证盘中最优卖点，收盘风控并非保证亏损不超过5%。','训练前半年选方案，随后两个半年验证；全部历史已反复研究，动态规则是新增探索，非独立样本外。','本次动态规则只检验个股趋势持续，不代表已实现板块、资金、消息综合持仓；不替换实时策略或下单。'])
 out=ROOT/'data/research/extended_holds_v6.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));arc=out.parent/'extended_hold_runs';arc.mkdir(exist_ok=True);(arc/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes())
 print(json.dumps({'selection':chosen,'rows':[dict(key=r['key'],segments=[{k:s['normal'][k] for k in ('return_pct','max_drawdown_pct','closed','mean_hold','over5','complete')} for s in r['segments']]) for r in rows]},ensure_ascii=False,indent=2))
if __name__=='__main__':main()
