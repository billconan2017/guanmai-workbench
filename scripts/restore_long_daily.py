"""Repair one explicitly opened history from one upstream revision reaching the local archive's first close."""
import argparse
import asyncio
from contextlib import closing
from datetime import date, datetime
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from dotenv import load_dotenv
load_dotenv(Path(os.environ.get('GUANMAI_CONFIG',Path.home()/'.config/guanmai/runtime.env')))
if 'GUANMAI_STATE' in os.environ:
    os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))
from app.chart_feed.models import check_code, check_day
from app.liangmai.client import liangmai
from app.services import daily_warehouse as daily, qfq_rebuild as qfq, qfq_archive
from app.services.data_evidence import SH
from app.services.history_repair import atomic_file
from app.services.market_session import stored_calendar


async def run(args):
    code,end=check_code(args.code),check_day(args.end)
    archive=qfq_archive.path_for(code)
    dates=qfq_archive.archive_dates(code,end)
    if not dates:raise ValueError('no verified local archive boundary')
    with closing(daily.connect()) as db:
        primary_start,known=qfq.bounds(db,code,end)
        first=min(dates | known)
    calendar=await stored_calendar()
    if end not in calendar:raise ValueError('target is not a verified exchange day')
    exchange='SH' if code.startswith(('60','68')) else 'SZ' if code.startswith(('00','30')) else 'BJ'
    params=dict(full_code=f'{code}.{exchange}',interval='d',cq='f',st=first.replace('-',''),
                et=end.replace('-',''),lt=(date.fromisoformat(end)-date.fromisoformat(first)).days+1)
    api='kline_vip_history' if exchange!='BJ' else 'market_bj_kline'
    seen=[]
    result=dict(code=code,api=api,params=params,archive=str(archive),archive_start=min(dates),
                archive_until=max(dates),archive_days=len(dates),previous_start=primary_start)
    await liangmai.connect()
    try:
        # One standard user-request slot, with a distinct live slot reserved for
        # the market feed. Wait until its current transport has completed as well.
        start=time.monotonic()
        deferred=[]
        while True:
            while liangmai.snapshot_circuit.status()['inflight']:
                await asyncio.sleep(.5)
            response=await liangmai.chart_request(api,params,timeout=30,
                    on_attempt=lambda:seen.append(datetime.now(SH).isoformat()))
            meta=response.get('_meta',{})
            if str(response.get('code'))!='429' or seen:
                break
            delay=max(1,float(meta.get('retryAfterSeconds') or 5))
            deferred.append(dict(at=datetime.now(SH).isoformat(),scope=meta.get('budgetScope','shared_cooldown'),wait=delay))
            print(json.dumps(deferred[-1],ensure_ascii=False),flush=True)
            await asyncio.sleep(delay)
        result['local_deferrals']=deferred
        result.update(elapsed=round(time.monotonic()-start,3),calls=len(seen),
                      provider_code=response.get('code'),transport_at=seen)
        if not response.get('ok'):raise ValueError(f"provider {response.get('code')}")
        bars,suspended=qfq.checked_rows(response.get('data'),code,end)
        result.update(fetched=response['_meta'].get('fetchedAt'),first=min(bars,default=None),last=max(bars,default=None),
                      count=len(bars),missing_archive=sorted(dates-bars.keys()-suspended))
        expected=dates|known|{d for d in calendar if min(dates)<=d<=end}
        missing=expected-bars.keys()-suspended
        if missing:raise ValueError('missing archive/session dates: '+','.join(sorted(missing)[:12]))
        with closing(daily.connect()) as db:
            qfq.publish(db,code,expected,bars,suspended,result['fetched'],first,end,api)
        result.update(status='complete',last_two=[bars[d] for d in sorted(bars)[-2:]])
    except (ValueError,RuntimeError) as e:
        result.update(status='gap',reason=str(e))
    finally:
        await liangmai.close()
        with atomic_file(args.output) as temp:temp.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps({k:result.get(k) for k in ('code','status','provider_code','calls','first','last','count','elapsed','reason')},ensure_ascii=False))
    return 0 if result['status']=='complete' else 1

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--code',required=True);parser.add_argument('--end',required=True)
    parser.add_argument('--output',required=True,type=Path)
    raise SystemExit(asyncio.run(run(parser.parse_args())))
