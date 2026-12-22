"""Reconstruct discovery from archived morning snapshots, never writing signals or orders."""
import argparse
import asyncio
from datetime import date,datetime,time
import json
import os
from pathlib import Path
import sys
from dotenv import dotenv_values
from sqlalchemy import text

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.services.data_evidence import SH
from app.services.intraday_discovery import select,MODEL,LIMIT


async def replay(conn,day,retained=False):
    start=datetime.combine(day,time(9,35),tzinfo=SH)
    stop=datetime.combine(day,time(11,25),tzinfo=SH)
    params=dict(day=day.isoformat(),start=start,stop=stop)
    prior=(await conn.execute(text("""SELECT code,evidence FROM wb_paper_signals
        WHERE trade_date=:day AND strategy='morning_dynamic_v2' AND created_at<:start"""),params)).mappings().all()
    if not prior:
        raise ValueError(f'{day}: prior candidates unavailable')
    existing=list(prior)
    events=(await conn.execute(text("""SELECT id,api,status,fetched_at FROM wb_evidence_history
        WHERE trade_date=:day AND api IN ('stockpool_strong','basic_stock_list','stockpool_limit_up','market_snapshot_all')
        AND fetched_at<:stop ORDER BY fetched_at,id"""),params)).mappings().all()
    evidence={}
    for event in events:
        key=event['api']
        at=event['fetched_at'].astimezone(SH)
        if key=='market_snapshot_all' and at<start and not retained:
            continue
        payload=[]
        if event['status']=='ready':
            payload=(await conn.execute(text('SELECT payload FROM wb_evidence_history WHERE id=:id'),{'id':event['id']})).scalar()
        previous=evidence.get(key,{})
        if (retained and key=='market_snapshot_all' and event['status'] in ('error','empty')
                and previous.get('status') in ('ready','local')):
            evidence[key]={**previous,'status':'local'}
        else:
            evidence[key]=dict(status=event['status'],payload=payload,fetched_at=at,archive_id=event['id'])
        if key!='market_snapshot_all' or at<start:
            continue
        for row in select(evidence,at,existing):
            existing.append(dict(code=row['code'],evidence=dict(origin=MODEL,row=row)))
            features=dict(**row,archive_ids={k:v['archive_id'] for k,v in evidence.items()})
            await conn.execute(text("""INSERT INTO wb_selection_samples(study,trade_date,code,cohort,observed_at,evidence)
                VALUES(:study,:day,:code,'outside',:at,CAST(:features AS jsonb)) ON CONFLICT DO NOTHING"""),
                dict(study=MODEL+('-retained-replay' if retained else '-replay'),day=day.isoformat(),code=row['code'],at=at,features=json.dumps(features,ensure_ascii=False)))
        if len(existing)-len(prior)>=LIMIT:
            break
    return len(existing)-len(prior)


async def main(days,retained):
    from app.database import engine
    try:
        for day in days:
            async with engine.begin() as conn:
                print(day,await replay(conn,day,retained),'reconstructed candidates')
    finally:await engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('days',type=date.fromisoformat,nargs='+')
    parser.add_argument('--retained',action='store_true',help='Replay the current fresh-cache rule as a separate study')
    args=parser.parse_args()
    config=dotenv_values(Path.home()/'.config/guanmai/runtime.env')
    os.environ.update({k:v for k,v in config.items() if v is not None})
    base=Path(os.environ.get('GUANMAI_STATE',str(Path.home()/'.local/share/guanmai/postgres')))
    os.environ.update(PG_HOST=str(base/'socket'),PG_DATABASE=os.environ.get('PG_DATABASE','postgres'),PG_PASSWORD='')
    asyncio.run(main(args.days,args.retained))
