"""Entry loss audit and fixed ablations; no activation, refilling or hindsight features."""
import sys,json,asyncio
from pathlib import Path
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'))
from sqlalchemy import text
from app.database import engine
from app.services.data_evidence import SH
from app.liangmai.parsing import records,source_date
from app.services.recent_replay import confirmation_gate,valid_bar
from app.services.exit_study import evaluate_exit
from app.services.entry_quality import FILTERS,features,accepts

def compare(rows,rule,hold):
    base=[r for r in rows if accepts(r['features'],'baseline')]
    kept=[r for r in base if accepts(r['features'],rule)]
    def path(r):return next(p for p in r['paths'] if p['hold']==hold)
    valid=[path(r)['net_pct'] for r in kept if path(r)['status']=='reference']
    removed=[path(r) for r in base if not accepts(r['features'],rule)]
    return {'rule':rule,'label':FILTERS[rule],'hold':hold,'candidates':len(kept),'evaluated':len(valid),
      'mean_net_pct':round(sum(valid)/len(valid),3) if valid else None,'win_rate':round(sum(v>0 for v in valid)/len(valid)*100,1) if valid else None,
      'worst':min(valid) if valid else None,'unknown_or_blocked':sum(path(r)['status'] not in ('reference','pending') for r in kept),
      'pending':sum(path(r)['status']=='pending' for r in kept),'removed_winners':sum(p['status']=='reference' and p['net_pct']>0 for p in removed),
      'removed_losers':sum(p['status']=='reference' and p['net_pct']<=0 for p in removed)}

async def main():
    asof='2026-10-09'
    async with engine.connect() as c:
        signals=(await c.execute(text("SELECT DISTINCT ON(trade_date,code) trade_date,code,name,evidence FROM wb_paper_signals WHERE trade_date BETWEEN '2026-09-18' AND :asof ORDER BY trade_date,code,id"),{'asof':asof})).mappings().all()
        cal=(await c.execute(text("SELECT payload FROM wb_evidence WHERE api IN ('basic_trade_calendar','calendar_previous_year','calendar_next_year')"))).scalars().all()
    calendar=sorted({d for payload in cal for x in payload if (d:=source_date(x))});samples=[]
    targets={(r['day'],r['code']) for r in json.loads((ROOT/'data/research/context_timeline_replay.json').read_text())['trades']}
    for s in signals:
        day,code=s['trade_date'],s['code'];keys=[f'paper_{k}:{day}:{code}' for k in ('minute','daily','limits')]
        async with engine.connect() as c:
            raw=(await c.execute(text('SELECT DISTINCT ON(api) api,payload FROM wb_evidence WHERE api=ANY(:keys) AND trade_date<=:asof ORDER BY api,fetched_at DESC'),{'keys':keys,'asof':asof})).mappings().all()
        data={r['api']:records(r['payload']) for r in raw};minute=data.get(keys[0],[]);daily=data.get(keys[1],[])
        f=features(day,minute,s['evidence']['row'].get('auction_pct'));entry=next((b for b in minute if b.get('t')==day+' 09:45:00'),None)
        db=next((b for b in daily if source_date(b.get('t'))==day),None)
        eligible=entry and valid_bar(entry) and entry['h']!=entry['l'] and db and valid_bar(db) and db['l']<=entry['o']<=db['h']
        paths=[dict(hold=h,**evaluate_exit(day,entry['o'],calendar,daily,[],data.get(keys[2],[]),asof,{'hold':h,'target':None,'stop':None})) if eligible else {'hold':h,'status':'unknown','reason':'入场参考价格无法核验'} for h in (1,2,3,5)]
        samples.append({'day':day,'code':code,'name':s['name'],'context_candidate':(day,code) in targets,'features':f,'paths':paths})
    comparisons=[]
    for split,start,end in [('earlier','2026-09-18','2026-09-24'),('later','2026-09-28',asof),('all','2026-09-18',asof)]:
        group=[r for r in samples if start<=r['day']<=end]
        comparisons.extend(dict(split=split,**compare(group,rule,h)) for rule in FILTERS for h in (1,2,3,5))
    report={'version':'entry-filter-audit-v1','generated_at':datetime.now(SH).isoformat(),'asof':asof,'samples':samples,'comparisons':comparisons,
      'decision':'仅研究，不升级：现有样本日期太少，且所有区间已被查看，不能作为未见样本验证。',
      'note':'按股票/日期去重，全部已冻结候选，不只挑亏损股。原承接与三个预设单因素过滤分别比较，不淘汰后补位。过滤特征只用竞价和09:35完成K线；09:40参考价和之后收益仅用于评估。后补行情重建不能证明实时可执行；缺少市场/限价证据依旧不能入场。较早/较晚日期分段是诊断，并非独立样本外验证。收益为独立每笔1万元费用后参考，不是账户收益。'}
    out=ROOT/'data/research/entry_filter_audit.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));print(json.dumps({'samples':len(samples),'context':[r for r in samples if r['context_candidate']],'comparisons':[r for r in comparisons if r['hold']==1]},ensure_ascii=False))
    await engine.dispose()
if __name__=='__main__':asyncio.run(main())
