"""Read-only random live audit. Do not enqueue repairs, watches or market requests."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import csv
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import random
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT),str(ROOT/'backend')]
if __name__ == '__main__':
    import os
    from dotenv import load_dotenv
    load_dotenv(Path(os.getenv('GUANMAI_CONFIG',Path.home()/'.config/guanmai/runtime.env')))
    os.environ.setdefault('PG_HOST',str(Path(os.getenv('GUANMAI_STATE',Path.home()/'.local/share/guanmai/postgres'))/'socket'))

from sqlalchemy import event, text
from app.database import engine
from app.market_hours import time_grid
from app.services.data_evidence import SH
from app.services import period_sources as periods
from app.services.market_session import session_state, stored_calendar
from scripts.backfill_local_history import dated_directory


def windows(at):
    # Leave one minute for the most recent transport. No noon or 09:30 labels.
    cutoff=(at-timedelta(minutes=1)).strftime('%H:%M')
    lo='13:01' if at.hour>=13 else '09:31'
    return [[hm for hm in time_grid(freq) if lo<=hm<=cutoff] for freq in (1,5)]


def inspect(body, day, minutes):
    session=next((d for d in body.get('days',[]) if d['day']==day),{})
    bars={b.get('time'):b for b in session.get('items',[]) if b.get('time') in minutes
          and b.get('t','')[:10]==day and (b.get('c') or 0)>0}
    sampled=[r for r in bars.values() if r.get('price_kind')=='sampled_quote']
    genuine=[r for r in bars.values() if r.get('price_kind') not in ('sampled_quote','native_close')
             and r.get('input_frequency')!='5m' and session.get('interval',1)==1
             and all(r.get(k) is not None for k in ('o','h','l','c','v','a'))
             and min(r['v'],r['a'])>=0 and (r['v']==0)==(r['a']==0)]
    latest=bars.get(max(bars,default=''),{})
    return dict(prices=len(bars),quotes=len(sampled),measured=len(genuine),
                youzi_quotes=sum(r.get('source')=='market_snapshot_youzi' for r in sampled),
                latest=latest.get('time'),source_at=latest.get('source_at'),
                observed_at=latest.get('observed_at'),source=latest.get('source'),
                missing=' '.join(m for m in minutes if m not in bars))


async def audit(folder):
    at=datetime.now(SH)
    day=at.date().isoformat()
    seed=int(day.replace('-',''))
    minutes,fives=windows(at)
    if not minutes or session_state(day,await stored_calendar())['state']!='open':
        raise RuntimeError('no confirmed trading minutes')
    roster_day,universe=await dated_directory(day)
    if str(roster_day)!=day or len(universe)<5000:
        raise RuntimeError('no verified roster')
    sample=random.Random(seed).sample(sorted(universe),100)
    rows=[]
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8899',timeout=3,trust_env=False) as client:
        for code in sample:
            start=time.monotonic()
            row=dict(code=code,http=0,status='error',prices=0,quotes=0,measured=0,youzi_quotes=0,
                     candles=0,eligible=0,missing=' '.join(minutes),error='')
            try:
                resp=await client.get('/api/workbench/chart-period/'+code,params=dict(day=day,period='trend'))
                row['http']=resp.status_code
                resp.raise_for_status()
                body=resp.json()
                row.update(inspect(body,day,minutes),status=body['status'])
            except Exception as e:
                row['error']=type(e).__name__
            row['ms']=round((time.monotonic()-start)*1000,1)
            try:
                # 5m HTTP cold reads can queue work. Run its pure local builder only.
                frame=await periods.build_fives(code,day,at,sessions=1)
                got={b['t'][11:16]:b for b in frame['items'] if b['t'][:10]==day and b['t'][11:16] in fives}
                row.update(candles=len(got),eligible=sum(periods._usable_for_hour(b) for b in got.values()),
                           missing_5m=' '.join(t for t in fives if t not in got or not periods._usable_for_hour(got[t])))
            except Exception as e:
                row['error']+=' 5m:'+type(e).__name__
            rows.append(row)
            await asyncio.sleep(.05)
    async with engine.connect() as conn:
        packets=(await conn.execute(text("""SELECT api,status,count(*) n,max(fetched_at) latest
            FROM wb_evidence_history WHERE trade_date=:d AND api IN ('market_snapshot_all','market_snapshot_youzi')
            AND fetched_at BETWEEN :start AND :at GROUP BY api,status ORDER BY api,status"""),
            dict(d=day,start=at.replace(hour=13 if at.hour>=13 else 9,minute=0 if at.hour>=13 else 30,
                                        second=0,microsecond=0),at=at))).mappings().all()
    totals={key:sum(r[key] for r in rows) for key in ('prices','quotes','measured','youzi_quotes','candles','eligible')}
    report=dict(at=at,seed=seed,roster=len(universe),sample=len(rows),start=minutes[0],end=minutes[-1],
                expected_points=len(minutes)*len(rows),expected_fives=len(fives)*len(rows),
                **totals,full_prices=sum(r['prices']==len(minutes) for r in rows),
                full_fives=sum(r['eligible']==len(fives) for r in rows) if fives else None,
                price_pct=round(100*totals['prices']/len(minutes)/len(rows),3),
                http=Counter(r['http'] for r in rows),status=Counter(r['status'] for r in rows),
                p95_ms=sorted(r['ms'] for r in rows)[math.ceil(len(rows)*.95)-1],
                errors=sum(bool(r['error']) for r in rows),receipts=[dict(p) for p in packets])
    report['price_target_met']=(report['price_pct']>=99 and not report['errors'])
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    base=folder/at.strftime('百股验收-%Y%m%d-%H%M%S')
    with base.with_suffix('.csv').open('w',encoding='utf-8-sig',newline='') as file:
        writer=csv.DictWriter(file,fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)
    content=json.dumps(report,ensure_ascii=False,indent=2,default=str)
    base.with_suffix('.json').write_text(content)
    print(content)
    return report


async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path)
    folder=parser.parse_args().output or Path.home()/'下载'/datetime.now(SH).strftime('观脉行情接力-%Y%m%d')
    @event.listens_for(engine.sync_engine,'do_connect')
    def readonly(dialect,rec,args,kwargs):
        kwargs['server_settings']=dict(default_transaction_read_only='on',statement_timeout='5000')
    try:
        await audit(folder)
    finally:
        await engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
