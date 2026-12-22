"""Replay an already frozen case; never redraw based on the outcome."""
import argparse,json,hashlib
from datetime import datetime
from pathlib import Path
from study_portfolio_v4 import load_inputs,ROOT
from study_extended_holds_v6 import CASES
from app.services.portfolio_research import simulate


def main(frozen=None, output=None):
 frozen=frozen or ROOT/'data/research/random_case_20261010.json';case=json.loads(frozen.read_text());r=case['candidate']
 _,_,_,bars,errors,cal=load_inputs();ix=cal.index(r['day']);days=cal[ix:ix+21];out=[]
 for key,hold,rule in CASES:
  a=simulate([r],bars,cal,days[0],days[-1],hold,exit_rule=rule)
  out.append(dict(key=key,complete=a['complete'],trades=a['trades'],account_return_pct=a['return_pct'],max_account_drawdown_pct=a['max_drawdown_pct'],problems=a['problems']))
 quotes=[dict(day=d,held=i,**bars.get(r['code'],{}).get(d,{})) for i,d in enumerate(days)]
 report=dict(generated_at=datetime.now().astimezone().isoformat(),frozen_sha256=hashlib.sha256(frozen.read_bytes()).hexdigest(),case=case,results=out,daily=quotes,limitations=['随机抽自已有策略候选，不是全市场随机股票；单笔不能证明策略稳定性。','入场是历史分钟参考，非实盘成交；原有竞价字段缺失，不能将其说成通过实际竞价核验。','10万元研究账户，单票不超过2万元；普通股整手，费用滑点沿用v4。单笔净变化与账户收益分别展示。','原始日线公开行情档案；不据事后消息解释当时必然上涨。'])
 path=output or ROOT/'data/research/random_case_replay_20261010.json';path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
 print(json.dumps(report,ensure_ascii=False,indent=2))
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--case',type=Path);p.add_argument('--output',type=Path);args=p.parse_args()
 if bool(args.case)!=bool(args.output):p.error('--case and --output must be supplied together')
 if args.case and args.case.resolve()==args.output.resolve():p.error('output must not overwrite the frozen case')
 main(args.case,args.output)
