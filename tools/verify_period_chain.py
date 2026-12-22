"""Time first build and restart-safe local reads against the actual warehouses, without scheduling repairs."""
import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.database import engine
from app.liangmai.client import liangmai
from app.services.data_evidence import SH
from app.services.period_sources import resolve


async def probe(code,day):
    now=datetime.now(SH)
    day=day or now.date().isoformat()
    result=dict(code=code,day=day,asof=now.isoformat(),results={},
                source='正式本地仓，独立临时JSON分区，关闭补采')
    count=liangmai._stats['remoteCalls']
    try:
        with tempfile.TemporaryDirectory() as scratch:
            os.environ['GUANMAI_PERIOD_JSON_ROOT']=scratch
            for p in ('5m','1h','4h','day'):
                start=perf_counter()
                out=await resolve(code,day,p,'latest',now,enqueue=False)
                cold=(perf_counter()-start)*1000
                timings=[]
                for _ in range(20):
                    start=perf_counter()
                    out=await resolve(code,day,p,'latest',now,enqueue=False)
                    timings.append(round((perf_counter()-start)*1000,2))
                result['results'][p]=dict(rows=len(out['items']),status=out['status'],gaps=out['gaps'],
                    cold_ms=round(cold,2),hot_ms=timings,hot_p95_ms=sorted(timings)[18],
                    sources=sorted({r['source'] for r in out['items']}),session_grid=out.get('session_grid'),
                    current_count=out.get('current_count'),
                    display_history={k:v for k,v in out.get('display_history',{}).items() if k!='items'},
                    display_rows=len(out.get('display_history',{}).get('items',[])),
                    through=out.get('end') or (out['items'][-1]['t'] if out['items'] else None))
        result.update(remote_before=count,remote_after=liangmai._stats['remoteCalls'],
                      upstream_calls=liangmai._stats['remoteCalls']-count)
        return result
    finally:
        await engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--code',default='600198')
    parser.add_argument('--day')
    args=parser.parse_args()
    print(json.dumps(asyncio.run(probe(args.code,args.day)),ensure_ascii=False,indent=2))
