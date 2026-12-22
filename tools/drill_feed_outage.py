"""Exercise the real feed, HTTP routes, and Vue bundle with an isolated Postgres and real elapsed time.

The upstream name is redirected only inside this child. No host DNS, production
database or system clock is modified by the outage. Replay uses original dated
packets. In live mode, recovery awaits a new receipt through the production
gateway's normal pacing and records the transport receipt separately.
"""
import argparse
import asyncio
from contextlib import closing, suppress
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

SH = ZoneInfo('Asia/Shanghai')
ROOT = Path(__file__).resolve().parents[1]


def save(path, data):
    pending = path.with_suffix('.pending')
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    pending.replace(path)


def reserve_port():
    with closing(socket.socket()) as s:
        s.bind(('127.0.0.1',0))
        return s.getsockname()[1]


OUTAGE_SECONDS = 180
RECOVERY_SECONDS = 60
MIN_BASELINE = 5000
MIN_RECOVERY = 4500
PRIMARY = 'market_snapshot_all'
YOUZI = 'market_snapshot_youzi'


def _measure(payload, universe, received, now, api, restored=None):
    """Match the visible fresh_n: same minute, same A-share roster, real source ticks only."""
    from app.services.market_minute_store import snapshot_rows, youzi_rows
    if api == YOUZI:
        rows = youzi_rows(now.date(), payload, received, now)
    else:
        rows = snapshot_rows(now.date(), payload, received)
    valid = [r for r in rows if r['code'] in universe and r['quality']=='ok']
    latest = max((r['minute'] for r in valid), default=None)
    fresh = {r['code']:r['source_at'] for r in valid if r['minute']==latest and
             0 <= (now-datetime.fromisoformat(r['source_at'])).total_seconds()<=120}
    post = sum(datetime.fromisoformat(t) >= restored for t in fresh.values()) if restored else None
    return dict(fresh_n=len(fresh), post_restore_n=post, source_minute=latest,
                source_at=max(fresh.values(), default=None))


def _raw_receipt(day, api, since, last_id):
    """Passive observer. No production retry, HTTP fetch, write, archive or bar fallback."""
    import psycopg2
    options = '-c default_transaction_read_only=on -c statement_timeout=1800 -c lock_timeout=300'
    with closing(psycopg2.connect(host=str(Path.home()/'.local/share/guanmai/postgres/socket'),
            user=os.environ['USER'], dbname='postgres', port=55440,
            options=options, connect_timeout=2)) as conn, conn.cursor() as cur:
        cur.execute("""SELECT h.id,h.fetched_at,r.observed_at,r.attempted_at,r.quality,h.payload
            FROM wb_evidence_history h LEFT JOIN wb_feed_receipt r ON r.evidence_id=h.id
            WHERE h.trade_date=%s AND h.status='ready' AND h.api=%s AND h.fetched_at>=%s
                  AND h.id>%s ORDER BY h.id LIMIT 1""", (day,api,since,last_id))
        return cur.fetchone()


def _assess(row, api, restored, now, universe):
    """Distinguish database insertion from the wire clock. Never qualify a cached or repeated batch."""
    ident, committed, observed, attempted, quality, payload = row
    if api == YOUZI:
        # Youzi is independently labelled and never delivered to the LM fixture.
        observed = committed
    result = dict(id=ident, api=api, rows=len(payload) if isinstance(payload,list) else 0,
                  time_basis='transport_observed_at' if api==PRIMARY else 'archive_fetched_at',
                  received_at=observed.astimezone(SH).isoformat() if observed else None,
                  archived_at=committed.astimezone(SH).isoformat(),
                  attempted_at=attempted.astimezone(SH).isoformat() if attempted else None,
                  quality=quality, fresh_n=0, accepted=False)
    if (not observed or not restored <= observed <= committed <= now
            or now.date()!=restored.date() or (now-restored).total_seconds()>RECOVERY_SECONDS):
        return dict(result, reason='outside_recovery_window')
    if not isinstance(payload,list) or not payload:
        return dict(result, reason='invalid_packet')
    if api == PRIMARY:
        if quality!='ok' or not attempted or attempted>observed or attempted.date()!=restored.date():
            return dict(result, reason='no_fresh_transport')
        if any(not isinstance(r,dict) or r.get('src')=='youzi' for r in payload):
            return dict(result, reason='mixed_provider')
    elif api != YOUZI:
        return dict(result, reason='wrong_provider')
    result.update(_measure(payload, universe, observed, now, api, restored))
    if result['fresh_n']<MIN_RECOVERY:
        return dict(result, reason='insufficient_latest_minute')
    if result['post_restore_n'] < MIN_RECOVERY:
        return dict(result, reason='pre_restore_quotes')
    return dict(result, accepted=True,
                sha256=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest())


async def _observe(day, api, universe, restored, deadline, log, read=_raw_receipt):
    """Watch new commits once the loopback has already reconnected. Never prefetch."""
    import psycopg2
    last_id=0
    while time.monotonic()<deadline:
        try:
            row=await asyncio.to_thread(read,day,api,restored,last_id)
        except psycopg2.Error as exc:
            log['read_error']=type(exc).__name__
            row=None
        if not row:
            await asyncio.sleep(min(.5,max(0,deadline-time.monotonic())))
            continue
        last_id=row[0]
        info=await asyncio.to_thread(_assess,row,api,restored,datetime.now(SH),universe)
        log.setdefault('receipts',[]).append(info)
        if (info['received_at'] and restored<=datetime.fromisoformat(info['received_at'])<=datetime.now(SH)
                and (api==YOUZI or info['attempted_at'])):
            if not log.get('first_received_at'):
                log['first_received_at']=info['received_at']
            info['arrival_seconds']=round((datetime.fromisoformat(info['received_at'])-restored).total_seconds(),6)
            log.setdefault('first_arrival_seconds',info['arrival_seconds'])
        if info['accepted'] and time.monotonic()<=deadline:
            log['qualified_receipt']=info
            log['qualified_at']=datetime.now(SH).isoformat()
            log['recovery_seconds']=info['arrival_seconds']
            log['source_at']=info['source_at']
            log['received_at']=info['received_at']
            log['source_after_restore']=datetime.fromisoformat(info['source_at'])>=restored
            log['fresh_n']=info['fresh_n']
            return row[-1] if api==PRIMARY else None
    return None


def _cooldown_audit(transitions):
    """Prove the circuit honoured its real deadline, even if DNS restored a little earlier."""
    start=next((e for e in transitions if e.get('kind')=='cooldown' and e.get('failures')==2),None)
    if not start:
        return dict(ok=False,reason='no_second_failure_cooldown')
    at=datetime.fromisoformat(start['at'])
    until=datetime.fromisoformat(start['next_probe_at'])
    probe=next((datetime.fromisoformat(e['at']) for e in transitions if e.get('kind')=='probe'),None)
    return dict(entered=at.isoformat(), expires=until.isoformat(),
                seconds=(until-at).total_seconds(), first_probe_at=probe.isoformat() if probe else None,
                ok=bool((until-at).total_seconds()>=OUTAGE_SECONDS and probe and probe>=until))


def _verdict(live, receipt, recovery, seconds, elapsed, calls):
    """The timestamped transport and recovered status are both required, independently of UI timing."""
    within=0<=seconds<=RECOVERY_SECONDS and recovery['phase']=='live' and (recovery['fresh_n'] or 0)>=MIN_RECOVERY
    genuine=bool(live and within and receipt and receipt.get('api')==PRIMARY
                 and receipt.get('accepted') is True and receipt.get('quality')=='ok'
                 and receipt.get('fresh_n',0)>=MIN_RECOVERY and receipt.get('source_at')
                 and receipt['source_at']==recovery.get('source_at'))
    return dict(remote_recovery_verified=genuine,
                cooldown_ok=elapsed>=OUTAGE_SECONDS and calls==0,
                recovery_ok=genuine if live else within)


def prepare(directory, day, live):
    import psycopg2
    from psycopg2.extras import Json
    # Two unmodified provider packets four minutes apart so the replay clock and
    # source timestamps advance together across the real-world outage interval.
    options = dict(dbname='postgres', user=os.environ['USER'], port=55440)
    with psycopg2.connect(**options,host=str(Path.home()/'.local/share/guanmai/postgres/socket'),
                          options='-c default_transaction_read_only=on') as prod, prod.cursor() as c:
        c.execute("SELECT api,payload FROM wb_evidence WHERE trade_date=%s AND api IN ('basic_stock_list','basic_trade_calendar') AND status IN ('local','ready')",(day,))
        sources = dict(c.fetchall())
        assert len(sources)==2
        from app.liangmai.parsing import records
        from app.services.workbench import code_of
        universe=sorted({code_of(r) for r in records(sources['basic_stock_list']) if code_of(r)})
        save(directory/'universe.json',universe)
        packets=[]
        if live:
            # Leave seven minutes for the 30s hang, second failure, 180s outage,
            # recovery and UI checks inside the existing 15-minute systemd limit.
            deadline=time.monotonic()+480
            while True:
                c.execute("""SELECT h.payload,r.observed_at FROM wb_evidence_history h
                    JOIN wb_feed_receipt r ON r.evidence_id=h.id
                    WHERE h.trade_date=%s AND h.api='market_snapshot_all' AND h.status='ready'
                    AND r.quality='ok' AND r.attempted_at<=r.observed_at
                    AND r.observed_at BETWEEN clock_timestamp()-interval '2 minutes' AND clock_timestamp()
                    ORDER BY r.observed_at DESC,h.id DESC LIMIT 1""",(day,))
                row=c.fetchone()
                if row:
                    stamp=datetime.now(SH)
                    measured=_measure(row[0],set(universe),row[1].astimezone(SH),stamp,PRIMARY)
                    if measured['fresh_n']>=MIN_BASELINE:break
                if time.monotonic()>=deadline:raise RuntimeError('8分钟内未达到5000只实时基线，未开始断流')
                time.sleep(10)
            packets.append((row[0],row[1].astimezone(SH).isoformat()))
        for hm in (() if live else ('10:41','10:45')):
            t=datetime.fromisoformat(f'{day}T{hm}:00+08:00')
            c.execute("""SELECT payload,fetched_at FROM wb_evidence_history WHERE trade_date=%s
                AND api='market_snapshot_all' AND status='ready' AND fetched_at BETWEEN %s AND %s
                ORDER BY fetched_at,id LIMIT 1""",(day,t,t+timedelta(seconds=59)))
            pair=c.fetchone()
            if not pair:raise ValueError(f'缺少 {hm} 原始成功截面')
            packets.append((pair[0],pair[1].astimezone(SH).isoformat()))
    with psycopg2.connect(**options,host=str(directory/'pgsocket')) as isolated, isolated.cursor() as c:
        for api,rows in sources.items():
            c.execute("INSERT INTO wb_evidence(api,trade_date,status,payload,row_count) VALUES (%s,%s,'ready',%s,%s)",
                      (api,day,Json(rows),len(rows)))
    save(directory/'packets.json', packets)


def browser(url, output, stage, ui_now):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b=pw.chromium.launch()
        p=b.new_page(viewport={'width':1440,'height':900},timezone_id='Asia/Shanghai')
        if ui_now:
            p.clock.set_fixed_time(datetime.fromisoformat(ui_now))  # Use the recorded exchange day for date-bound requests.
        errors=[]
        p.on('pageerror',lambda err:errors.append(type(err).__name__))
        with p.expect_response(lambda response: '/screen?' in response.url, timeout=15000) as pending:
            p.goto(url+'/?mode=live&page=screen', wait_until='domcontentloaded')
        response=pending.value
        packet=response.json() if response.ok else {}
        rows=packet.get('rows') or []
        if packet.get('columns'):
            rows=(dict(zip(packet['columns'], values, strict=True)) for values in rows)
        verified_count=sum(type(r.get('pct_chg')) in (int,float) for r in rows)
        warning=p.locator('.feed-warning')
        if stage!='03-恢复':
            warning.wait_for(state='visible', timeout=14000)
        p.wait_for_function("document.body.innerText.includes('标的工作台')",timeout=12000)
        if verified_count:
            try:
                p.wait_for_function('expected => Array.from(document.querySelectorAll(".wb-breadth strong")).reduce((n, el) => n+Number(el.textContent), 0) === expected', arg=verified_count, timeout=5000)
            except Exception:
                pass  # Record the mismatch in the receipt even if a component failed to render.
        else:
            p.wait_for_timeout(100)
        body=p.locator('body').inner_text()
        data=dict(screen_http=response.status, screen_day=packet.get('date'),screen_quoted_codes=verified_count,warning=warning.first.inner_text() if warning.count() else '',body_chars=len(body),
                  screen_title='标的工作台' in body,page_errors=errors,
                  coverage_text=p.locator('.minute-coverage').inner_text(),
                  breadth_figures=p.locator('.wb-breadth strong').all_text_contents(),
                  phase=p.locator('.context-workbench').get_attribute('data-feed-phase'))
        p.screenshot(path=output/(stage+'.png'))
        if stage!='03-恢复':
            p.goto(url+'/?mode=live&page=overview',wait_until='domcontentloaded')
            p.locator('.feed-warning').wait_for(state='visible',timeout=10000)
            p.wait_for_timeout(1000)
            data['overview_times']=p.locator('.market-freshness').all_text_contents()
            data['overview_stale_cards']=p.locator('.market-freshness[data-freshness=stale]').count()
            p.screenshot(path=output/(stage+'-总览.png'))
        save(output/(stage+'-页面.json'),data)
        b.close()


async def exercise(work, output, day, dist, live):
    import httpx
    import uvicorn
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from app.routers.workbench import router
    from app.routers.chart_feed import router as charts
    from app.routers.minute_watch import router as watch
    from app.routers.live import router as live_router
    from app.routers.review import router as review_router
    from app.services import market_feed, market_minute_store, market_minute_coverage, workbench
    from app.liangmai.client import liangmai
    from app.database import engine
    packets=json.loads((work/'packets.json').read_bytes())
    started=time.monotonic()
    base=datetime.now(SH) if live else max(datetime.fromisoformat(packets[0][1]),datetime.fromisoformat(packets[1][1])-timedelta(seconds=240))+timedelta(seconds=2)
    class ReplayClock(datetime):
        @classmethod
        def now(cls,tz=None):
            value=base+timedelta(seconds=time.monotonic()-started)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)
    if not live:
        # The receipt writer now reads fetchedAt from the actual transport. In a
        # replay its collection clock must match the session used by the reader.
        from app.liangmai import client as transport_module
        from app.services import market_session
        # The live UI waits for /session.today to match its own clock before
        # asking for /screen. Run both ends on the recorded trading day.
        market_session.datetime = ReplayClock
        transport_module.datetime = ReplayClock
        market_feed.datetime=market_minute_coverage.datetime=workbench.datetime=ReplayClock
        liangmai.snapshot_circuit.clock=lambda:ReplayClock.now(SH).timestamp()
    daydate=base.date()
    assert daydate.isoformat()==day
    state={'mode':'hang','requests':[]}
    universe=set(json.loads((work/'universe.json').read_bytes()))
    observations={api:dict(first_received_at=None,received_at=None,source_at=None,recovery_seconds=None,
                           time_basis='transport_observed_at' if api==PRIMARY else 'archive_fetched_at')
                  for api in (PRIMARY,YOUZI)}
    observers={}
    photos=[]
    queued=None
    restored_event=asyncio.Event()

    def reopen():
        # This runs independently of the browser, the status poller and the
        # original producer. Do not leave the reserved port down while waiting
        # for a live packet: the first legal 180s probe would hit the outage.
        liangmai.gateway=f'http://liangmai.pro:{good_port}/api/gateway'
        state.update(mode='ready', restored=time.monotonic(), restored_at=datetime.now(SH),
                     before_probe=liangmai.snapshot_circuit.status()['upstream_calls'])
        if live:
            for api in (PRIMARY,YOUZI):
                observers[api]=asyncio.create_task(_observe(
                    day,api,universe,state['restored_at'],state['restored']+RECOVERY_SECONDS,observations[api]))
        restored_event.set()

    async def fixture(reader,writer):
        try:
            head=await reader.readuntil(b'\r\n\r\n')
            endpoint=head.split(b' ',2)[1].split(b'?',1)[0].rsplit(b'/',1)[-1].decode('ascii')
            # Only a dummy token is configured. Do not store URLs or headers.
            mode=state['mode']; state['requests'].append(dict(mode=mode,api=endpoint,elapsed=round(time.monotonic()-started,3)))
            if mode=='hang':
                if endpoint=='market_snapshot_all':
                    await asyncio.sleep(30)  # Primary hangs; standby returns bare 502 immediately.
                status='502 Bad Gateway'; data=b'{}'
            elif mode=='ready' and endpoint in (PRIMARY,'market_quote_all') and not state.get('relay_used'):
                # One recovery probe only. No other route can consume this packet.
                state['relay_used']=True
                packet=await asyncio.shield(observers[PRIMARY]) if live else packets[1][0]
                status='200 OK' if packet else '503 Service Unavailable'
                data=json.dumps({'code':0 if packet else 503,'data':packet},separators=(',',':')).encode()
            else:
                status='503 Service Unavailable';data=b'{}'
            writer.write(f'HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n'.encode()+data)
            await writer.drain()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
    fixture_server=await asyncio.start_server(fixture,'127.0.0.1',0)
    good_port=fixture_server.sockets[0].getsockname()[1]
    unavailable=socket.socket()
    unavailable.bind(('127.0.0.1',0))  # reserved, never listen
    bad_port=unavailable.getsockname()[1]
    real_dns=socket.getaddrinfo
    def isolated_dns(host,port,*args,**kw):
        if host in ('liangmai.pro',b'liangmai.pro'):
            return real_dns('127.0.0.1',bad_port if state['mode']=='down' else good_port,*args,**kw)
        return real_dns(host,port,*args,**kw)
    socket.getaddrinfo=isolated_dns
    liangmai.gateway=f'http://liangmai.pro:{good_port}/api/gateway'
    assert liangmai.settings.liangmai_token=='unusable-local-drill'
    await liangmai.connect()
    await workbench.save_evidence('market_snapshot_all',day,{'ok':True,'data':packets[0][0]})
    await market_minute_store.write_snapshot(day,packets[0][0],datetime.fromisoformat(packets[0][1]))
    app=FastAPI()
    for r in (router,charts,watch,live_router,review_router):app.include_router(r)
    app.mount('/',StaticFiles(directory=dist,html=True),name='real-frontend')
    with closing(socket.socket()) as listener:
        listener.bind(('127.0.0.1',0));listener.listen(50);listener.setblocking(False)
        url='http://127.0.0.1:'+str(listener.getsockname()[1])
        server=uvicorn.Server(uvicorn.Config(app,log_level='error',access_log=False,lifespan='off'))
        serving=asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started:await asyncio.sleep(.05)
        transport=httpx.AsyncClient(base_url=url,timeout=8,trust_env=False)
        reads=[]
        async def get(tag):
            raw=await transport.get('/api/workbench/market-feed-status')
            raw.raise_for_status()
            row=raw.json()
            reads.append(dict(event=tag,elapsed=round(time.monotonic()-started,3),raw=row))
            save(output/'状态端点原始输出.json',reads)
            return row
        async def retry():
            raw=await transport.post('/api/workbench/market-feed-retry')
            raw.raise_for_status()
            return raw.json()
        async def photo(tag):
            proc=await asyncio.create_subprocess_exec('/usr/bin/env','python3',__file__,'--browser',url,'--stage',tag,'--output',str(output),*(['--ui-now',ReplayClock.now(SH).isoformat()] if not live else []))
            try:
                if await asyncio.wait_for(proc.wait(),90):
                    raise RuntimeError(f'浏览器验收失败 {tag}')
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.terminate()
                    await proc.wait()
        summary=dict(day=day,recovery_source='live_provider' if live else 'recorded_provider_packet',remote_recovery_verified=False,
                     loopback_test=True, simulated_session_start=base.isoformat(),wall_start=datetime.now(SH).isoformat(),
                     upstream='process-local liangmai.pro',refused_loopback_port=bad_port,
                     # An interrupted browser must not leave a partial all-true
                     # map for the existing scheduler's idempotence check.
                     checks=dict(page_nonblank=False,banner_and_lag=False,
                                 cooldown_calls_le_1=False,recovery_60s_4500=False),
                     packet_receipts=[dict(receipt_at=s,rows=len(p),sha256=hashlib.sha256(json.dumps(p,sort_keys=True).encode()).hexdigest()) for p,s in packets])
        restore_timer=None
        try:
            baseline=await get('healthy-baseline')
            summary['baseline_fresh_n']=baseline['fresh_n']
            assert baseline['fresh_n']>=MIN_BASELINE and baseline['phase']=='live',baseline
            assert (await retry())['retry_status']=='scheduled'
            # One scheduled round can contain a standby and a same-round retry.
            for _ in range(85):
                await asyncio.sleep(1)
                row=await get('first-request-in-flight')
                if row['failures']:break
            assert row['error_code']=='502' and row['failures']==1,row
            photos.append(asyncio.create_task(photo('01-挂住30秒后502')))
            await asyncio.sleep(max(0,60.1-(time.monotonic()-started)))
            while (await get('wait-for-next-normal-slot'))['retry_after_seconds']:await asyncio.sleep(.25)
            liangmai.gateway=f'http://liangmai.pro:{bad_port}/api/gateway'
            state['mode']='down'
            cut=time.monotonic()
            summary['cut_at']=datetime.now(SH).isoformat()
            restore_timer=asyncio.get_running_loop().call_later(OUTAGE_SECONDS,reopen)
            assert (await retry())['retry_status']=='scheduled'
            for _ in range(40):
                await asyncio.sleep(.15)
                row=await get('second-request-refused')
                if row['circuit']=='cooldown':break
            assert row['circuit']=='cooldown' and row['failures']==2,row
            initial=row['upstream_calls']
            summary['cooldown_started_at']=row['transitions'][-1]['at']
            summary['cooldown_until']=row['next_probe_at']
            photos.append(asyncio.create_task(photo('02-空端口冷却')))
            queued=asyncio.create_task(market_feed._scheduled(day))
            attempts=[]
            while not restored_event.is_set():
                attempts.append((await retry())['retry_status'])
                await get('cooldown')
                with suppress(TimeoutError):
                    await asyncio.wait_for(restored_event.wait(),10)
            restored=state['restored']
            pre=state['before_probe']
            until=restored+RECOVERY_SECONDS
            recovery=await get('reconnect')
            while time.monotonic()<until:
                # The already queued normal producer owns the first legal
                # probe. Never manufacture a second production poll.
                if queued.done() and not recovery['retry_after_seconds'] and not recovery['inflight']:
                    await retry()
                recovery=await get('await-fresh-local-rows')
                if recovery['phase']=='live' and (recovery['fresh_n'] or 0)>=MIN_RECOVERY:
                    break
                await asyncio.sleep(min(.4,max(0,until-time.monotonic())))
            seconds=time.monotonic()-restored
            elapsed=restored-cut
            receipt=observations[PRIMARY].get('qualified_receipt')
            outcome=_verdict(live,receipt,recovery,seconds,elapsed,pre-initial)
            cooldown=_cooldown_audit(recovery.get('transitions',[]))
            summary.update(circuit_audit=cooldown,first_received_at=observations[PRIMARY].get('first_received_at'),
                first_qualified_receipt_at=receipt['received_at'] if receipt else None,
                restored_at=state['restored_at'].isoformat(),
                production_receipt=receipt,production_retry=None,provider_observations=observations,
                first_pass_at=recovery['as_of'] if outcome['recovery_ok'] else None,
                remote_recovery_verified=outcome['remote_recovery_verified'],
                cooldown_window_seconds=round(elapsed,6), recovery_seconds=round(seconds,6),
                upstream_calls_during_cooldown=pre-initial, recovery_fresh_n=recovery['fresh_n'],
                upstream_requests_seen=state['requests'], manual_retry_results=attempts,
                recovery_phase=recovery['phase'])
            # Preserve timing evidence even if a browser check fails or stalls.
            summary['checks'].update(cooldown_calls_le_1=outcome['cooldown_ok'] and cooldown['ok'],
                                     recovery_60s_4500=outcome['recovery_ok'])
            if not outcome['recovery_ok']:
                summary['recovery_failure']=('no_qualified_new_receipt' if live and not receipt
                                             else 'local_status_not_recovered_in_time')
            save(output/(day+'.json'),summary)
            photos.append(asyncio.create_task(photo('03-恢复')))
            if live:
                # The secondary window continues even when the primary recovers
                # first. Its outcome must not affect the primary pass/fail.
                second=observations[YOUZI]
                try:
                    await observers[YOUZI]
                except Exception as exc:
                    second['read_error']=type(exc).__name__
                second['within_60s']=bool(second.get('qualified_receipt'))
                summary['youzi_comparison']=second
            await asyncio.gather(*photos)
            frames=[json.loads((output/(tag+'-页面.json')).read_bytes()) for tag in ('01-挂住30秒后502','02-空端口冷却','03-恢复')]
            summary['checks'].update(
                page_nonblank=all(f['screen_title'] and not f['page_errors'] and
                    any(s.strip().isdecimal() and int(s)>0 for s in f.get('breadth_figures',[])) for f in frames),
                banner_and_lag=all('行情滞后' in f['warning'] and '最近截面' in f['warning'] for f in frames[:2]) and not frames[2]['warning']
                    and all(f.get('overview_stale_cards',0)>0 and all('滞后' in t for t in f['overview_times']) for f in frames[:2]))
            if not all(summary['checks'].values()):raise RuntimeError('有未通过的演练项')
        finally:
            if restore_timer:
                restore_timer.cancel()
            tasks=[*observers.values(),*photos]
            if queued:
                tasks.append(queued)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            summary['wall_end']=datetime.now(SH).isoformat()
            save(output/(day+'.json'),summary)
            server.should_exit=True
            await serving
            await transport.aclose()
            await market_feed.stop()
            await liangmai.close()
            await engine.dispose()
            socket.getaddrinfo=real_dns
            fixture_server.close();await fixture_server.wait_closed();unavailable.close()


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--day',default=datetime.now(SH).date().isoformat())
    cli.add_argument('--live',action='store_true',help='After reconnect, await a new accepted receipt from the one production gateway')
    cli.add_argument('--output',required=True,type=Path)
    cli.add_argument('--dist',type=Path,default=ROOT/'frontend/dist')
    cli.add_argument('--browser')
    cli.add_argument('--stage')
    cli.add_argument('--ui-now')
    cli.add_argument('--child',type=Path)
    args=cli.parse_args()
    output=args.output.resolve();output.mkdir(parents=True,exist_ok=True)
    if args.browser:return browser(args.browser,output,args.stage,args.ui_now)
    if args.child:return asyncio.run(exercise(args.child,output,args.day,args.dist,args.live))
    if args.live and (args.day!=datetime.now(SH).date().isoformat() or not any(a<=datetime.now(SH).strftime("%H:%M")<b for a,b in [("09:31","11:22"),("13:01","14:52")])):
        raise SystemExit("真实演练须在当日连续交易时段，且留满8分钟")
    pg=sorted(Path('/usr/lib/postgresql').glob('*/bin/initdb'))[-1].parent
    with tempfile.TemporaryDirectory(prefix='guanmai-feed-drill-') as tmp:
        work=Path(tmp);sock=work/'pgsocket';sock.mkdir(mode=0o700)
        env={**os.environ,'PG_HOST':str(sock),'PG_PORT':'55440','PG_USER':os.environ['USER'],'PG_DATABASE':'postgres','PG_PASSWORD':'',
             'PYTHONPATH':str(ROOT/'backend'),'LIANGMAI_TOKEN':'unusable-local-drill','LIANGMAI_GATEWAY':'http://127.0.0.1:1',
             'SCHEDULER_ENABLED':'false','REDIS_PORT':'1','YOUZI_KEY':'','YOUZI_BASE':'http://127.0.0.1:1'}
        if args.live:
            # The loopback relay also waits for the next normal paced production
            # slot. Its client timeout must not truncate the 60s acceptance window.
            env.update(LIANGMAI_TIMEOUT='60', LIANGMAI_TOTAL_TIMEOUT='65')
        for name in ('STATE','HEALTH_ROOT','DAILY_ROOT','CHART_ROOT','SNAPSHOT_ROOT','MARKET_MINUTE_ROOT','DATAHUB_CACHE_ROOT','PERIOD_JSON_ROOT'):
            env['GUANMAI_'+name]=str(work/name);(work/name).mkdir()
        cluster=work/'pg'
        subprocess.run([pg/'initdb','-D',cluster,'-A','trust','--no-locale','-E','UTF8'],check=True,stdout=subprocess.DEVNULL)
        subprocess.run([pg/'pg_ctl','-D',cluster,'-l',work/'postgres.log','-o',f"-k {sock} -h '' -p 55440",'-w','start'],check=True,stdout=subprocess.DEVNULL)
        try:
            subprocess.run([sys.executable,'-m','alembic','upgrade','head'],cwd=ROOT/'backend',env=env,check=True)
            prepare(work,args.day,args.live)
            subprocess.run([sys.executable,__file__,'--day',args.day,'--child',work,'--output',output,'--dist',args.dist.resolve(),*(['--live'] if args.live else [])],env=env,check=True)
        finally:
            subprocess.run([pg/'pg_ctl','-D',cluster,'-m','fast','-w','stop'],check=True,stdout=subprocess.DEVNULL)


if __name__=='__main__':
    main()
