"""Fixed 1/2/3/5-session exits; monthly continuous-account diagnostics."""
import json,hashlib
from datetime import datetime
from pathlib import Path
from study_portfolio_v4 import load_inputs,ROOT
from app.services.portfolio_research import simulate
from app.services.monthly_research import monthly


def main():
 source,raw,variants,bars,errors,cal=load_inputs();rows=[]
 for k,label in variants.items():
  for hold in (1,2,3,5):
   train=simulate(raw['selected'][k],bars,cal,'2025-01-01','2025-06-30',hold,.002)
   normal=simulate(raw['selected'][k],bars,cal,'2025-01-01','2026-06-30',hold)
   stress=simulate(raw['selected'][k],bars,cal,'2025-01-01','2026-06-30',hold,.002)
   months=monthly(normal);sm=monthly(stress)
   for m,s in zip(months,sm):m['stress_return_pct']=s['return_pct']
   rows.append(dict(key=f'{k}_{hold}',label=label,hold=hold,style='超短' if hold<=2 else '短线',normal=normal,stress=stress,months=months,positive_months=sum(m['return_pct']>0 for m in months),train=train))
 eligible=[r for r in rows if r['train']['complete'] and r['train']['closed']>=30 and r['train']['entry_days']>=20 and r['train']['return_pct']>0 and r['train']['max_drawdown_pct']>=-10]
 chosen=max(eligible,key=lambda r:r['train']['return_pct'])['key'] if eligible else None
 report=dict(version='short-monthly-v5',generated_at=datetime.now().astimezone().isoformat(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),training_selection=chosen,automatic_activation=False,rows=rows,archive_errors=errors,code_sha256={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (Path(__file__),ROOT/'scripts/study_portfolio_v4.py',ROOT/'backend/app/services/portfolio_research.py',ROOT/'backend/app/services/monthly_research.py')},decision='仅训练前半年选择：'+(chosen or '无通过方案')+'。固定方案连续回放，训练月份包含在总收益中，不是逐月挑选赢家。',limitations=['2025年1月至2026年6月共18个月，包含2025全年，不包含2026全年。每个方案全程10万元起步，跨月跨年持仓连续，不是每月重置资金。','1/2日列为超短、3/5日列为短线，是本研究分组。目标退出受停牌和跌停阻塞时会顺延。','月度收益来自净值变化，含未平仓估值；成交笔数和盈利占比按卖出月归属，两个口径不能混用。','月末持仓天数仅计收盘仍有仓位的交易日；存在缺失行情的方案全部标暂估，不因好看的收益优选。','延用v4全部交易成本与成交假设。新增2日退出属探索扩展；所有历史已看过，不是独立样本外或实盘收益。','相较v4，本次保留跨半年持仓，例如2025-06-30入场不再因半年截止被排除，且资金连续，不能与三个独立半年收益相加比较。','压力方案按更高滑点独立计算整手数量，月度收益分母也不同，因此个别月份压力收益可能略高，不能当作成本有利。','本轮未增加资金、改变实盘策略或自动执行交易。'])
 out=ROOT/'data/research/short_monthly_v5.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
 arc=out.parent/'short_monthly_runs';arc.mkdir(exist_ok=True);(arc/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes())
 print(json.dumps({'selected':chosen,'rows':[dict(key=r['key'],net=r['normal']['return_pct'],dd=r['normal']['max_drawdown_pct'],closed=r['normal']['closed'],win=r['normal']['win_rate'],positive_months=r['positive_months'],complete=r['normal']['complete'],stress=r['stress']['return_pct']) for r in rows]},ensure_ascii=False,indent=2))
if __name__=='__main__':main()
