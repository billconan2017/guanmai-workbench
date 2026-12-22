"""Compare the old single ranking with four rankings against frozen observations.
Read-only to the ledger. Reconstructed coverage is not a retroactive buy or profit.
"""
import argparse, asyncio, json, sys
from pathlib import Path
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'))
from sqlalchemy import text
from app.database import engine
from app.liangmai.client import liangmai
from app.liangmai.parsing import records
from app.services.auction_evidence import RANKINGS,merge_rankings
from app.services.recent_replay import choose_candidates
from app.services.selection_funnel import LIMITS
from app.services.data_evidence import SH

async def main(days):
 await liangmai.connect();samples=[]
 try:
  async with engine.connect() as c:
   batches=(await c.execute(text("SELECT trade_date,payload FROM wb_paper_batches WHERE phase='pre' ORDER BY trade_date DESC LIMIT :n"),{'n':days})).mappings().all()
   for b in reversed(batches):
    previous=b['payload'].get('previous_date')
    prior=(await c.execute(text("SELECT payload FROM wb_paper_batches WHERE trade_date=:d AND phase='review'"),{'d':previous})).scalar()
    if not prior:continue
    day=b['trade_date'];hot={r['code'] for r in prior.get('rows',[])};results={}
    for i,api in enumerate(RANKINGS):
     results[api]=await liangmai.call(api,dict(tradeDate=day,period='0',type=str(i+1)),timeout=8)
    merged=merge_rankings(results,day);baseline=merge_rankings({RANKINGS[0]:results[RANKINGS[0]]},day)
    old=choose_candidates(baseline['data'],day,hot,limit=LIMITS['auction']);new=choose_candidates(merged['data'],day,hot,limit=LIMITS['auction'])
    sample=dict(day=day,observation=len(hot),single_rank=len(baseline['data']),merged_rank=len(merged['data']),
      single_covered=len(hot&{r['code'] for r in baseline['data']}),merged_covered=len(hot&{r['code'] for r in merged['data']}),
      single_selected=len(old),merged_selected=len(new),new_candidates=[dict(code=r['code'],name=r['name'],score=r['score']) for r in new if r['code'] not in {x['code'] for x in old}],
      sources=merged['_meta']['coverage'],conflicts=merged['_meta']['conflictCodes'])
    samples.append(sample);print(json.dumps(sample,ensure_ascii=False),flush=True)
  report=dict(version='auction-coverage-v1',generated_at=datetime.now(SH).isoformat(),days=len(samples),samples=samples,
    conclusion='扩展竞价排行覆盖，不改变评分、仓位或入场时段。该对照为当前重取的历史响应，不能证明当时可获得，也不产生历史成交或胜率。')
  out=ROOT/'data/research/auction_coverage_audit.json';out.parent.mkdir(parents=True,exist_ok=True);out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
 finally:await liangmai.close();await engine.dispose()
if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--days',type=int,default=6);args=parser.parse_args();asyncio.run(main(max(1,min(20,args.days))))
