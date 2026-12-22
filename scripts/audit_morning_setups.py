"""Replay completed-bar setups on frozen pools, without creating account trades.
Shape coverage is not an executable backtest: historical quotes/limits/context are
not reconstructed from subsequent closing data and no win rate is invented.
"""
import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from sqlalchemy import text
from app.database import engine
from app.liangmai.client import liangmai
from app.liangmai.parsing import records
from app.services.data_evidence import SH, quote_time
from app.services.dynamic_entry import signal, completed_bars, VERSION
from app.services.recent_replay import confirmation_gate


async def main(days):
    folder=ROOT/'data/research/morning_replay';folder.mkdir(parents=True,exist_ok=True)
    today=datetime.now(SH).date().isoformat();samples=[];details=[]
    await liangmai.connect()
    try:
        async with engine.connect() as c:
            pre=(await c.execute(text("SELECT trade_date,payload FROM wb_paper_batches WHERE phase='pre' AND trade_date<:d ORDER BY trade_date DESC LIMIT :n"),{'d':today,'n':days})).mappings().all()
            jobs=[]
            for b in reversed(pre):
                previous=b['payload'].get('previous_date')
                close=(await c.execute(text("SELECT payload,created_at FROM wb_paper_batches WHERE phase='review' AND trade_date=:d"),{'d':previous})).mappings().first()
                if not close or close['created_at'].astimezone(SH).date().isoformat()!=previous:continue
                eligible={s['row']['code'] for s in b['payload'].get('signals',[]) if s['strategy']==b['payload'].get('primary','close_auction_v2')}
                jobs.extend((b['trade_date'],r,r['code'] in eligible) for r in close['payload'].get('rows',[]))
        sem=asyncio.Semaphore(2)
        async def replay(job):
            day,row,opening=job;code=row['code'];cache=folder/f'{day}-{code}.json'
            async with sem:
                if cache.exists():bars=json.loads(cache.read_text())
                else:
                    compact=day.replace('-','')
                    response=await liangmai.call('kline_history',dict(full_code=code,interval='5',cq='n',st=compact+'093000',et=compact+'113000',lt=30),ttl=3600,timeout=8)
                    bars=records(response.get('data')) if response.get('ok') else []
                    if bars:cache.write_text(json.dumps(bars,ensure_ascii=False))
            valid=completed_bars(bars,datetime.fromisoformat(day+'T11:30:00').replace(tzinfo=SH))
            legacy=opening and confirmation_gate(day,bars)['state']=='confirmed'
            first=None;late=None
            for bar in valid:
                now=quote_time(bar['t'])+timedelta(seconds=1)
                decision=signal(bars,now,opening)
                if decision['state']=='confirmed':
                    event=dict(time=now.strftime('%H:%M'),setup=decision['setup'],reference=decision['reference'])
                    if first is None:first=event
                    if now.strftime('%H:%M')>='10:00' and late is None:late=event
            return dict(day=day,code=code,name=row['name'],bars=len(valid),complete=len(valid)==24,auction_passed=opening,old_opening_passed=bool(legacy),first=first,after_ten=late)
        details=await asyncio.gather(*(replay(job) for job in jobs))
        for day in sorted({r['day'] for r in details}):
            rows=[r for r in details if r['day']==day]
            result=dict(day=day,observations=len(rows),complete=sum(r['complete'] for r in rows),with_data=sum(r['bars']>0 for r in rows),old_opening=sum(r['old_opening_passed'] for r in rows),dynamic_shapes=sum(r['first'] is not None for r in rows),added_shapes=sum(r['first'] is not None and not r['old_opening_passed'] for r in rows),first_after_ten=sum(r['first'] is not None and r['first']['time']>='10:00' for r in rows))
            samples.append(result);print(json.dumps(result,ensure_ascii=False),flush=True)
        report=dict(version=VERSION,generated_at=datetime.now(SH).isoformat(),samples=samples,details=details,setups=dict(Counter(r['first']['setup'] for r in details if r['first'])),scope='形态覆盖回放；不是完整可成交回测，不计算胜率。使用前晚冻结池、逐根完整K线；历史市场/板块、实时价、涨跌停核验仍是执行必需条件。',prospective_orders_written=0)
        path=ROOT/'data/research/morning_setup_audit.json';path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    finally:
        await liangmai.close();await engine.dispose()

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--days',type=int,default=6)
    asyncio.run(main(max(1,min(20,p.parse_args().days))))
