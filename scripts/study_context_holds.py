"""Counterfactual holding paths for the exact context replay candidates; no execution writes."""
import asyncio,json,sys,hashlib
from pathlib import Path
from datetime import datetime
from collections import Counter
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'))
from sqlalchemy import text
from app.database import engine
from app.liangmai.parsing import records,source_date
from app.services.recent_replay import valid_bar,confirmation_gate
from app.services.exit_study import evaluate_exit
from app.services.data_evidence import SH
HOLDS=(1,2,3,5,10)

def summarize(samples,holds):
    selected=[s for s in samples if all(next((p for p in s['paths'] if p['hold']==h),{}).get('status')=='reference' for h in holds)]
    rows=[]
    for h in holds:
        values=[next(p for p in s['paths'] if p['hold']==h)['net_pct'] for s in selected]
        rows.append({'hold':h,'count':len(values),'mean_net_pct':round(sum(values)/len(values),3) if values else None,
          'win_rate':round(sum(v>0 for v in values)/len(values)*100,1) if values else None,'worst_net_pct':min(values) if values else None})
    return {'holds':list(holds),'codes':[s['day']+':'+s['code'] for s in selected],'rows':rows}

async def main():
    source=ROOT/'data/research/context_timeline_replay.json';replay=json.loads(source.read_text());asof=replay['end']
    async with engine.connect() as c:
        cal=(await c.execute(text("SELECT payload FROM wb_evidence WHERE api IN ('basic_trade_calendar','calendar_previous_year','calendar_next_year')"))).scalars().all()
    calendar=sorted({d for payload in cal for x in payload if (d:=source_date(x))})
    samples=[]
    for trade in replay['trades']:
        day,code=trade['day'],trade['code'];keys=[f'paper_{kind}:{day}:{code}' for kind in ('minute','daily','limits')]
        async with engine.connect() as c:
            rows=(await c.execute(text('SELECT DISTINCT ON(api) api,payload,fetched_at FROM wb_evidence WHERE api=ANY(:keys) ORDER BY api,fetched_at DESC'),{'keys':keys})).mappings().all()
        data={r['api']:records(r['payload']) for r in rows}
        entry=next((b for b in data.get(keys[0],[]) if b.get('t')==day+' 09:45:00'),None)
        sample={'day':day,'code':code,'name':trade['name'],'original_state':trade['state'],'entry_price':None,'paths':[],
          'source_times':{r['api']:r['fetched_at'].isoformat() for r in rows},'execution_verified':False,'original_gate':confirmation_gate(day,data.get(keys[0],[]))}
        entry_daily=next((b for b in data.get(keys[1],[]) if source_date(b.get('t'))==day),None)
        if entry and valid_bar(entry) and entry['h']!=entry['l'] and entry_daily and valid_bar(entry_daily) and entry_daily['l']<=entry['o']<=entry_daily['h']:
            sample['entry_price']=entry['o']
            daily=data.get(keys[1],[]);limits=data.get(keys[2],[])
            for hold in HOLDS:
                p=evaluate_exit(day,entry['o'],calendar,daily,[],limits,asof,{'hold':hold,'target':None,'stop':None})
                p['hold']=hold
                if p['status']=='reference':
                    interval=[b for b in daily if day<source_date(b.get('t'))<=p['exit_date'] and valid_bar(b)]
                    p['next_day_onward_low_pct']=round((min(b['l'] for b in interval)/entry['o']-1)*100,3)
                    p['next_day_onward_high_pct']=round((max(b['h'] for b in interval)/entry['o']-1)*100,3)
                sample['paths'].append(p)
        else:sample['paths']=[{'hold':h,'status':'unknown','reason':'缺少09:40参考入场K线，或与当日日线价格区间不一致'} for h in HOLDS]
        samples.append(sample)
    report={'version':'context-hold-study-v1','asof':asof,'generated_at':datetime.now(SH).isoformat(),'samples':samples,
      'common':[summarize(samples,hs) for hs in [(1,2),(1,2,3,5),HOLDS]],
      'statuses':{str(h):dict(Counter(next(p for p in s['paths'] if p['hold']==h)['status'] for s in samples)) for h in HOLDS},
      'replay_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
      'note':'仅对综合回放的4笔竞价候选作假设价格路径研究：绕过未通过的市场确认，假设按09:45结束K线开盘价（09:40参考价）买入，每笔1万元、整手、含原模拟佣金/税费/双向滑点。不是综合策略实际收益；缺少涨跌停价时成交未核验。T+N为买入后第N个交易日收盘；缺失及未到期不填零。分组使用相同成熟样本；样本少且来自已看过区间，不据此确定最优持有期。'}
    out=ROOT/'data/research/context_hold_study.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));print(json.dumps(report,ensure_ascii=False,indent=2))
    await engine.dispose()
if __name__=='__main__':asyncio.run(main())
