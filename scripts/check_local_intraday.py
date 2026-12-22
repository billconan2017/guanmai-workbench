"""Check a running workbench snapshot and measure concurrent local reads. No trades."""
import argparse
import asyncio
from datetime import date
import json
import math
from time import perf_counter

import httpx


async def check_stream(client, params, initial, seconds, watch=False):
    """Prove a new source timestamp arrived without counting heartbeats or corrections."""
    cursor=initial['version']
    last_time=initial['rows'][-1]['time']
    kind=None
    renew_at=perf_counter()+90
    try:
        async with asyncio.timeout(seconds):
            async with client.stream('GET','/stream',params=params,
                                     headers={'Last-Event-ID':cursor},timeout=None) as response:
                response.raise_for_status()
                assert response.headers['content-type'].startswith('text/event-stream')
                async for line in response.aiter_lines():
                    if watch and perf_counter()>=renew_at:
                        renewed=await client.post('/api/workbench/chart-watch',params=params)
                        renewed.raise_for_status()
                        if renewed.json()['status']!='queued':
                            raise SystemExit('未能续订本次采集')
                        renew_at=perf_counter()+90
                    if line.startswith('event: '):
                        kind=line[7:]
                    elif line.startswith('data: '):
                        change=json.loads(line[6:])
                        assert change['code']==params['code'] and change['date']==params['date']
                        if kind=='bars':
                            assert change['base']==cursor
                        elif kind!='snapshot':
                            raise ValueError('未知推送类型')
                        cursor=change['version']
                        times=[r['time'] for r in change['rows']]
                        assert times==sorted(set(times))
                        if kind=='bars' and times and times[-1]>last_time:
                            print(f"增量推送 {last_time} → {times[-1]}，本次新增或修订 {len(times)} 根")
                            return
                        if kind=='snapshot' and times:
                            last_time=times[-1]
    except TimeoutError:
        raise SystemExit(f'{seconds} 秒内未收到增长的源时间，最后基线 {last_time}')
    raise SystemExit('推送连接在新分钟到达前关闭')


async def run(args):
    params={'code':args.code,'date':args.day}
    async with httpx.AsyncClient(base_url=args.base,trust_env=False,timeout=12) as client:
        if args.watch:
            enrolled=await client.post('/api/workbench/chart-watch',params=params)
            enrolled.raise_for_status()
            if enrolled.json()['status']!='queued':
                raise SystemExit('采集登记状态 '+enrolled.json()['status'])
        until=perf_counter()+(args.wait if args.watch else 0)
        while True:
            response=await client.get('/intraday',params=params)
            response.raise_for_status()
            initial=response.json()
            if initial['rows'] or perf_counter()>=until:break
            await asyncio.sleep(1)
        if not initial['rows']:
            raise SystemExit('本地暂无数据，采集状态 '+initial['collection']['status'])
        times=[r['time'] for r in initial['rows']]
        assert times==sorted(set(times)) and all(t[:10]==args.day for t in times)
        async def read():
            start=perf_counter()
            res=await client.get('/intraday',params=params)
            res.raise_for_status()
            assert res.json()['code']==args.code
            return (perf_counter()-start)*1000
        ms=sorted(await asyncio.gather(*(read() for _ in range(args.readers))))
        print(f"{args.code} {args.day} {initial['frequency']} · {len(times)} 根 · 最后源时间 {times[-1]} · 状态 {initial['collection']['status']}")
        print(f"本机 HTTP 并发 {args.readers} · 中位数 {ms[(len(ms)-1)//2]:.1f} ms · P95 {ms[math.ceil(len(ms)*.95)-1]:.1f} ms")

        if args.stream_wait:
            await check_stream(client,params,initial,args.stream_wait,args.watch)


if __name__=='__main__':
    parser=argparse.ArgumentParser(__doc__)
    parser.add_argument('--base',default='http://127.0.0.1:8899')
    parser.add_argument('--code',default='600198')
    parser.add_argument('--day',required=True,type=lambda s:date.fromisoformat(s).isoformat())
    parser.add_argument('--readers',type=int,default=20,choices=range(1,101),metavar='1..100')
    parser.add_argument('--watch',action='store_true',help='登记一次有限期采集，再读取本地')
    parser.add_argument('--wait',type=int,default=45)
    parser.add_argument('--stream-wait',type=int,choices=range(1,901),metavar='1..900',help='盘中等待一次真正新增分钟的 SSE 增量，单位秒')
    asyncio.run(run(parser.parse_args()))
