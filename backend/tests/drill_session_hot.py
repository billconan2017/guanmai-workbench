"""Standalone 60 s SSE + 300 s mock outage drill, only over a private Unix socket.

From backend: PYTHONPATH=. ../.venv/bin/python -B tests/drill_session_hot.py
The gateway transport, market status, calendar, and minute reader are fixtures.
No application startup jobs, account writes, host changes or live requests.
"""
import asyncio
from collections import Counter
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import statistics
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
import uvicorn

from app.config import Settings
from app.liangmai.client import LiangmaiClient
from app.liangmai.snapshot_circuit import SnapshotCircuit
from app.routers import chart_feed as chart
from app.services.data_evidence import SH
from app.services.session_hot import SessionHot, market_rows


def rss_kib():
    return int(Path('/proc/self/statm').read_text().split()[1])*4


async def drill(tmp):
    day='2026-12-18'
    code='000001'
    start=datetime.fromisoformat(day+'T13:10:05+08:00')
    begin=time.monotonic()
    def elapsed():
        return time.monotonic()-begin
    def now():
        return start+timedelta(seconds=elapsed())
    wires=[]
    stats=Counter()
    latencies=[]
    timeline=[]
    hot=chart.hot=SessionHot(now)
    async def gateway(req):
        api=req.url.path.split('/')[-1]
        status=502 if 61<=elapsed()<361 else 200
        wires.append([round(elapsed(),3),api,status])
        if status==502:
            return httpx.Response(502)
        ts=now().isoformat()
        data=[dict(dm=f'{i:06}',t=ts,pc=0.5,p=10,v=11) for i in range(1,5101)]
        return httpx.Response(200,json=dict(code=0,data=data))
    cli=LiangmaiClient(Settings(_env_file=None,liangmai_token='fixture',
                                liangmai_snapshot_cooldown=60))
    cli._http=httpx.AsyncClient(transport=httpx.MockTransport(gateway))
    cli.snapshot_circuit=SnapshotCircuit(tmp/'break.json',clock=lambda:now().timestamp())
    cli._attempt_budget.clock=now
    sent={}
    rows=[]
    async def read(*_):
        return dict(code=code,date=day,rows=rows.copy(),version=str(len(rows)),quality={},
                    frequency='1m',collection={'source_time':rows[-1]['time']} if rows else {})
    async def days():
        return [day]
    async def status():
        s=cli.snapshot_circuit.status()
        return dict(phase='stale' if s['failures'] else 'live',stale=bool(s['failures']),
                    as_of=now().isoformat(),source_at=s['last_source_at'],error_code=s['error_code'])
    chart.snapshots=SimpleNamespace(entries={},read=read)
    chart.stored_calendar=days
    chart._feed_status=status
    app=FastAPI()
    app.include_router(chart.router)
    socket=str(tmp/'sse.sock')
    server=uvicorn.Server(uvicorn.Config(app,uds=socket,lifespan='off',log_level='error'))
    task=asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(.01)
    before=rss_kib()
    stream_url='http://local/api/live/stream?date='+day
    async def consume(url):
        transport=httpx.AsyncHTTPTransport(uds=socket)
        async with httpx.AsyncClient(transport=transport,timeout=22,trust_env=False) as local:
            async with local.stream('GET',url) as resp:
                assert resp.status_code==200
                async for line in resp.aiter_lines():
                    if line==': heartbeat':
                        stats['heartbeats']+=1
                    if line.startswith('event: '):
                        kind=line[7:]
                        stats[kind]+=1
                    if line.startswith('data: '):
                        data=json.loads(line[6:])
                        if kind=='market':
                            stats[data['phase']]+=1
                        if kind in ('bars','snapshot') and data['version'] in sent:
                            latencies.append(round((elapsed()-sent[data['version']])*1000,2))
        raise RuntimeError('unexpected SSE disconnect')
    clients=[asyncio.create_task(consume(stream_url+suffix)) for suffix in ('','&code='+code)]
    try:
        for sec in range(430):
            await asyncio.sleep(max(0,sec-elapsed()))
            for t in clients:
                if t.done():
                    t.result()
            if sec==0 or sec>=61 and cli.snapshot_circuit.status()['retry_after_seconds']==0:
                result=await cli.call('market_snapshot_all')
                quotes=market_rows(result.get('data'),now()) if result['ok'] else {}
                hot.publish(day,quotes,'market_snapshot_all')
                state=cli.snapshot_circuit.status()
                timeline.append(dict(second=round(elapsed(),3),code=result['code'],
                                   fresh=result['_meta'].get('freshCodes'),wait=state['retry_after_seconds'],
                                   retained=len(hot.market),state=state['circuit'],rss_kib=rss_kib()))
                if sec>=361 and result['ok']:
                    break
            if sec and sec<=60:
                # One minute of archived OHLC per second.
                label=datetime.fromisoformat(day+'T09:30')+timedelta(minutes=sec)
                rows.append(dict(time=label.strftime('%Y-%m-%d %H:%M:%S'),code=code,
                                 open=10,close=10,high=10,low=10,quality='ok',
                                 volume_lots=10,amount_yuan=10000,source='fixture'))
                sent[str(sec)]=elapsed()
                hot.invalidate(day,[code])
            if sec==61:
                print(json.dumps(dict(healthy_seconds=elapsed(),events=stats,delivered=len(latencies),
                                      p95_ms=statistics.quantiles(latencies,n=100)[94])),flush=True)
        for i in range(5):
            label=datetime.fromisoformat(day+'T10:31')+timedelta(minutes=i)
            rows.append(dict(time=label.strftime('%Y-%m-%d %H:%M:%S'),code=code,
                             open=10,close=10,high=10,low=10,quality='ok',
                             volume_lots=10,amount_yuan=10000,source='fixture'))
        hot.invalidate(day,[code])
        await asyncio.sleep(1)
        report=dict(mock_only=True,wall_seconds=round(elapsed(),2),outage_seconds=300,
                    wires=wires,rounds=timeline,events=stats,
                    rows_after=len(hot.bars(day,code,'1m') or []),
                    latency_ms=dict(n=len(latencies),p50=statistics.median(latencies),
                                    p95=statistics.quantiles(latencies,n=100)[94],maximum=max(latencies)),
                    rss_kib=dict(start=before,end=rss_kib()))
        print(json.dumps(report),flush=True)
        assert stats['stale'] and stats['live'] and stats['bars']>=60
        assert all(not t.done() for t in clients) and report['rows_after']==65
        assert timeline[-1]['fresh']>=4500 and timeline[-1]['second']-361<60
    finally:
        for t in clients:
            t.cancel()
        await asyncio.gather(*clients,return_exceptions=True)
        server.should_exit=True
        await task
        await cli.close()


if __name__=='__main__':
    logging.disable(logging.WARNING)
    with TemporaryDirectory() as tmp:
        asyncio.run(drill(Path(tmp)))
