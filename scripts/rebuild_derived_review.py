"""Rebuild chart partitions and review JSON from existing local receipts.

Default is read-only PostgreSQL. --record-gaps is insert-only and never queues
a download. Per-day output makes interruption and restart visible.
"""
import argparse
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
import psycopg2
from app.services import derive,market_mood
from app.config import get_settings

KEYS=['market_snapshot_all','basic_stock_list','stockpool_limit_up','stockpool_limit_down',
      'stockpool_broken_board','anomaly_emotion_cycle']


def evidence(cur,day):
    cur.execute("""select api,status,payload,fetched_at from wb_evidence
                   where trade_date=%s and api=any(%s)""",(day,KEYS))
    return {k:dict(status=s,payload=p,fetched_at=t) for k,s,p,t in cur.fetchall()}


def rebuild(start,end,conn,record_gaps=False):
    start,end=date.fromisoformat(start),date.fromisoformat(end)
    clock=time.monotonic()
    dates=sorted(x.name[5:] for x in derive.WAREHOUSE.glob('date=????-??-??')
                 if x.is_dir() and start<=date.fromisoformat(x.name[5:])<=end)
    failed=[]
    with conn.cursor() as cur:
        prev=None
        previous={}
        for day in dates:
            try:
                info=derive.rebuild_day(day)
                ev=evidence(cur,day)
                mood=market_mood.summarize(ev,previous,day,prev)
                saved=derive.write_day_jsons(day,ev,mood)
                counts=info['periods']['5m']
                n=counts['verified_symbols']
                if record_gaps and n<5000:
                    cur.execute("""insert into data_gaps (dataset,key,reason,backfillable)
                      values ('derive_coverage',%s,%s,false) on conflict do nothing""",
                      (day,f'原生1分钟覆盖 {n}/5000，衍生图形不作为复盘依据'))
                print(json.dumps(dict(day=day,elapsed=info['elapsed_s'],symbols_1m=n,
                      native_5m_only=counts['native_5m_only'],market_sample=saved['breadth'].get('pool_total'),
                      rows={p:x['rows'] for p,x in info['periods'].items()},
                      skipped=all(x['skipped'] for x in info['periods'].values()))),flush=True)
                previous,prev=ev,day
            except Exception as ex:
                failed.append(day)
                print(json.dumps(dict(day=day,error=type(ex).__name__)),flush=True)
                previous,prev={},None
    print(json.dumps(dict(total=len(dates),failures=failed,seconds=round(time.monotonic()-clock,2))))
    return bool(failed)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('start')
    p.add_argument('end')
    p.add_argument('--record-gaps',action='store_true')
    a=p.parse_args()
    cfg=get_settings()
    with closing(psycopg2.connect(host=cfg.pg_host, port=cfg.pg_port,user=cfg.pg_user,
                 dbname=cfg.pg_database,password=cfg.pg_password or None)) as conn:
        conn.set_session(readonly=not a.record_gaps,autocommit=True)
        sys.exit(rebuild(a.start,a.end,conn,a.record_gaps))
