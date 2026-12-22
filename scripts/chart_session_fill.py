"""Chart-only lunch/close repair. XMIN batches first, then isolated native tail gaps."""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import fcntl
import json
from collections import defaultdict
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'backend')]
if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.getenv('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))

from app.adapters.youzi import fetch_minutes, SOURCE_API
from app.adapters import sina
from app.chart_feed import market_minutes, published_candles, watch_minutes
from app.liangmai.bar_units import verified_lots
from app.services import hour_chart
from app.database import engine
from app.liangmai.parsing import records
from app.market_hours import time_grid
from app.services import merge_sources
from app.services.data_evidence import SH, quote_time
from app.services.derive import _write_json
from app.services.market_session import stored_calendar, session_state
from app.youzi.market import youzi
from scripts.backfill_local_history import dated_directory


def window(at):
    hm = at.strftime('%H:%M')
    if '11:31' <= hm < '12:55':
        return '11:30'
    if '15:01' <= hm < '15:34':
        return '15:00'


def missing(day, end, codes, root=None):
    path = merge_sources._path(root)
    required = {t for t in time_grid(1) if '09:30' < t <= end}
    if not path.is_file():
        return sorted(codes)
    # Presence is a checkpoint only for the exact clock grid, never max(ts).
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        complete = set()
        for symbol, times in db.execute("""SELECT symbol,group_concat(substr(ts,12,5))
            FROM minute_publications WHERE day=? AND ts<=? GROUP BY symbol""",
            (day, f'{day} {end}:00')):
            if required <= set(times.split(',')):
                complete.add(symbol[:6])
    return sorted(set(codes) - complete)


def tail_plan(day, end, rows):
    # Never request halted/placeholder-only stocks. The final 1–2 zero-trade
    # minutes are sometimes omitted by XMIN; compare two overlap bars first.
    if not any((r['amount_yuan'] or 0)>0 and (r['volume_lots'] or 0)>0 for r in rows):
        return []
    known={r['ts'][11:16] for r in rows}
    gaps=sorted(t for t in time_grid(1) if '09:30'<t<=end and t not in known)
    last=quote_time(day+' '+end+':00')
    if not 1<=len(gaps)<=2 or gaps!=[(last-timedelta(minutes=i)).strftime('%H:%M')
                                      for i in reversed(range(len(gaps)))]:
        return []
    return [last-timedelta(minutes=i) for i in reversed(range(len(gaps)+2))]


def verified_tail(code, day, rows, slots, response, received):
    if not slots or not response.get('ok'):
        return []
    decoded=watch_minutes.decode(code,day,slots,response,received).rows
    if [quote_time(r['time']) for r in decoded]!=slots:
        return []
    prior={r['ts']:r for r in rows}
    for r in decoded[:2]:
        before=prior.get(r['time'])
        if not before or any(before[k]!=r[k] for k in merge_sources.PRICES):
            return []
    raw=list(records(response.get('data')))
    previous=decoded[1]['close']
    out=[]
    for r in decoded[2:]:
        originals=[b for b in raw if quote_time(b.get('t'))==quote_time(r['time'])]
        if r['time'] in prior or len(originals)!=1:
            return []
        b=originals[0]
        # The general validator discards unverifiable VWAP. Preserve a zero
        # pair only if both fields explicitly arrived and the price is flat.
        if b.get('v')==0 and b.get('a')==0 and all(r[k]==previous for k in merge_sources.PRICES):
            r=dict(r,volume_lots=0,amount_yuan=0)
        elif not ((r['volume_lots'] or 0)>0 and (r['amount_yuan'] or 0)>0):
            return []
        previous=r['close']
        out.append(r)
    return out


async def repair_tails(day, end, codes):
    stats={'requested':0,'published':0,'no_trade_minutes':0,'unverified':0}
    gateway=watch_minutes.liangmai
    if not codes or len(codes)>150 or gateway._attempt_budget.path is None:
        return stats
    await gateway.connect()
    try:
        wait_until=0
        faults=0
        for code in codes:
            if code.startswith(('92','8','4')):
                # The separate BJ gateway supports 5m and above only.
                continue
            rows=await asyncio.to_thread(merge_sources.read_bars,day,code)
            slots=tail_plan(day,end,rows)
            if not slots:
                continue
            await asyncio.sleep(max(0,wait_until-time.monotonic()))
            at=datetime.now(SH)
            if at.date().isoformat()!=day or window(at+timedelta(seconds=20))!=end:
                break
            budget=gateway._attempt_budget
            capacity=await asyncio.to_thread(budget.capacity,at)
            if capacity['total_used']>=min(90,budget.safe_rate) or not capacity['available']:
                stats['deferred']='budget'
                break
            wait_until=time.monotonic()+3  # up to 20 starts/min during breaks only
            stats['requested']+=1
            reply=await watch_minutes.request(code,slots,False)
            received=datetime.now(SH)
            if not reply.get('ok'):
                faults+=1
                if faults>=2 or '429' in str(reply.get('code')):
                    stats['deferred']='transport'
                    break
                continue
            faults=0
            current=await asyncio.to_thread(merge_sources.read_bars,day,code)
            verified=verified_tail(code,day,current,slots,reply,received)
            if verified:
                changed=await merge_sources.publish_native(code,day,verified,received)
                stats['published']+=sum(changed.values())
                stats['no_trade_minutes']+=sum(r['volume_lots']==0 for r in verified)
            else:
                stats['unverified']+=1
    finally:
        await gateway.close()
    return stats


def odd_lot_codes(day, end, root=None):
    path=merge_sources._path(root)
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        rows=db.execute("""SELECT DISTINCT symbol FROM minute_publications
            WHERE day=? AND ts<=? AND json_extract(payload,'$.src')='youzi'
            AND json_extract(payload,'$.volume_lots') IS NULL
            AND json_extract(payload,'$.amount_yuan')>0""",(day,f'{day} {end}:00'))
        return {r[0][:6] for r in rows}


async def odd_lots(day, end, codes):
    stats=dict(requested=0,verified=0,published=0)
    targets=await asyncio.to_thread(odd_lot_codes,day,end)
    async with httpx.AsyncClient(timeout=6,trust_env=False) as client:
        wait_until=0
        faults=0
        for code in sorted(targets.intersection(codes))[:120]:
            bars=await asyncio.to_thread(market_minutes.chart_minutes,code,day,datetime.now(SH))
            needs={r['ts']:r for r in bars if r['src']=='youzi' and r['volume_lots'] is None
                   and (r['amount_yuan'] or 0)>0 and '09:31'<r['ts'][11:16]<=end}
            if not needs:
                continue
            await asyncio.sleep(max(0,wait_until-time.monotonic()))
            at=datetime.now(SH)
            if at.date().isoformat()!=day or window(at+timedelta(seconds=20))!=end:
                break
            wait_until=time.monotonic()+3
            stats['requested']+=1
            response=await sina.fetch_minutes(client,code,day,at)
            if not response:
                faults+=1
                if faults>=2:
                    break
                continue
            faults=0
            now=datetime.now(SH)
            selected=[]
            for row in response:
                t=quote_time(row['minute']).strftime('%Y-%m-%d %H:%M:%S')
                if t not in needs:
                    continue
                alt=merge_sources.candle(symbol=code,ts=t,src='sina',source=sina.SOURCE_API,
                    open=row['open'],high=row['high'],low=row['low'],close=row['price'],
                    volume_lots=row['volume'],amount_yuan=row['amount'],fetched_at=now)
                if market_minutes.confirmed_odd_lot(needs[t],alt):
                    selected.append(row)
            if selected:
                stats['verified']+=len(selected)
                # The XMIN original remains the publication. Its independent
                # alternate is eligible on charts only after its own receipt.
                await merge_sources.publish_public('sina',sina.SOURCE_API,{code:selected},day,now)
                check=await asyncio.to_thread(market_minutes.chart_minutes,code,day,now)
                stats['published']+=sum(r['ts'] in needs and r.get('confirmed_odd_lot',False) for r in check)
    return stats


def checked_five(code,day,end,raw,received,minutes):
    """Accept only a corroborated closing suffix or a matching reported 5m."""
    target=f'{day} {end}:00'
    found=[r for r in raw if r.get('code')==code and r.get('t')==target]
    if len(found)!=1 or end not in hour_chart.FIVE:
        return None
    r=found[0]
    bar=hour_chart.read_bars([dict(t=target,o=r.get('open'),h=r.get('high'),l=r.get('low'),
        c=r.get('close'),v=r.get('volume'),a=r.get('amount'),source='柚子原生5分钟',
        source_api='youzi_xmin_5m',volume_basis='native_lots')],[day],5,received).get(target)
    if not bar:
        return None
    left=quote_time(target)-timedelta(minutes=5)
    known=[b for b in minutes if left<quote_time(b['ts'])<=quote_time(target)]
    if len(known)<5 and (not code.startswith('92') or end not in ('11:30','15:00')):
        return None
    if not verified_lots([bar]):
        prior=next((b for b in minutes if quote_time(b['ts'])==left),None)
        if (bar['v']!=0 or bar['a']!=0 or bar['h']!=bar['l'] or not prior
                or prior['close']!=bar['c'] or any(b['volume_lots']!=0 for b in known)):
            return None
    if (not 3<=len(known)<=5 or any(b['code']!=code or quote_time(b['ts'])!=left+timedelta(minutes=i)
                                    for i,b in enumerate(known,1))
            or bar['o']!=known[0]['open'] or bar['h']!=max(b['high'] for b in known)
            or bar['l']!=min(b['low'] for b in known) or bar['c']!=known[-1]['close']
            or any(b['amount_yuan'] is None for b in known)
            or abs(bar['a']-sum(b['amount_yuan'] for b in known))>len(known)):
        return None
    return dict(bar,code=code,published_at=received.isoformat(),quality='ok',missing_minutes=[])


def uncertain_intervals(day,end,root=None):
    """Find suspicious quantities on the raw grid, then check all known alternatives."""
    path=merge_sources._path(root)
    targets=defaultdict(set)
    if not path.is_file():
        return targets
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        rows=db.execute("""WITH source AS (
                SELECT symbol,ts,json_extract(payload,'$.volume_lots') v,json_extract(payload,'$.amount_yuan') a,
                json_extract(payload,'$.low') l,json_extract(payload,'$.high') h FROM minute_publications
                WHERE day=? AND ts<=?)
            SELECT symbol,ts FROM source WHERE v IS NULL OR a IS NULL
            OR (v>0 AND abs(a/(v*100)-(l+h)/2)>(h-l)/2+0.011+h*0.5/v)""",(day,f'{day} {end}:00'))
        for symbol,t in rows:
            stamp=quote_time(t)
            targets[symbol[:6]].add((stamp+timedelta(minutes=(-stamp.minute)%5)).strftime('%H:%M'))
    return targets


async def closing_fives(day,end,codes):
    from app.youzi import market
    path=published_candles.tail_path(day)
    data=json.loads(path.read_bytes()) if path.exists() else {}
    need=await asyncio.to_thread(uncertain_intervals,day,end)
    for code in sorted(codes):
        if not code.startswith('92') or end in data.get(code,{}):
            continue
        bars=await asyncio.to_thread(merge_sources.read_bars,day,code)
        if tail_plan(day,end,bars):
            need[code].add(end)
    targets=sorted((c for c in need if need[c]-data.get(c,{}).keys()),
                   key=lambda c:(end not in need[c],c))
    stats=dict(targets=len(targets),batches=0,saved=0)
    wait_until=time.monotonic()+6
    for i in range(0,min(len(targets),800),20):
        await asyncio.sleep(max(0,wait_until-time.monotonic()))
        at=datetime.now(SH)
        if at.date().isoformat()!=day or window(at+timedelta(seconds=38))!=end:
            stats['deferred']='session'
            break
        wait_until=time.monotonic()+7
        chunk=targets[i:i+20]
        stats['batches']+=1
        try:
            reply=await asyncio.wait_for(market.minute(chunk,'5',day),timeout=35)
        except TimeoutError:
            stats['deferred']='timeout'
            break
        if not reply.get('ok'):
            stats['deferred']=reply.get('code') or 'upstream'
            break
        received=datetime.now(SH)
        for code in chunk:
            minutes=await asyncio.to_thread(merge_sources.read_bars,day,code)
            for hm in sorted(need[code]-data.get(code,{}).keys()):
                row=checked_five(code,day,hm,reply['series'].get(code,[]),received,minutes)
                if row:
                    data.setdefault(code,{})[hm]=row
                    stats['saved']+=1
        if stats['saved']:
            path.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
            _write_json(path,data)
    return stats


async def sweep(max_batches, delay, folder, *, tails_only=False, odd_only=False, five_only=False):
    now = datetime.now(SH)
    day, end = now.date().isoformat(), window(now)
    if not end or session_state(day, await stored_calendar())['state'] != 'open':
        return {'status': 'outside_session'}
    active_day, codes = await dated_directory(day)
    if str(active_day) != day or len(codes) < 1000:
        raise RuntimeError('missing current stock roster')
    if odd_only:
        return await odd_lots(day,end,codes)
    name='chart-tails' if tails_only else 'chart-fill'
    target = folder/f'{name}-{day}-{end.replace(":", "")}.json'
    due = await asyncio.to_thread(missing, day, end, codes)
    if five_only:
        return await closing_fives(day,end,due)
    result = dict(day=day, through=end, roster=len(codes), missing_before=len(due),
                  received=0, bars=0, published=0, batches=0, failures=0,
                  started=now.isoformat(), status='running')
    _write_json(target, result)
    failed, next_at = 0, 0
    for start in range(0, 0 if tails_only else min(len(due), 20*max_batches), 20):
        await asyncio.sleep(max(0, next_at-time.monotonic()))
        at = datetime.now(SH)
        if at.date()!=now.date() or window(at)!=end:
            result['status']='paused'
            break
        if shutil.disk_usage(folder).free < 5*1024**3:
            raise RuntimeError('insufficient disk for derived candles')
        chunk = due[start:start+20]
        result['batches'] += 1
        next_at=time.monotonic()+delay
        try:
            async with asyncio.timeout(18):
                data=await fetch_minutes(chunk, day, at)
            rows={k:v for k,v in data.items() if k in chunk and v}
            if not rows:
                raise ValueError('empty batch')
            received = datetime.now(SH)
            changes=await merge_sources.publish_public('youzi', SOURCE_API, rows, day, received)
            result['published']+=sum(changes.values())
            result['received']+=len(rows)
            result['bars']+=sum(map(len,rows.values()))
            failed=0
        except (TimeoutError, ValueError, OSError) as exc:
            failed+=1
            result['failures']+=1
            result['last_error']=type(exc).__name__
            next_at=time.monotonic()+min(60,delay*2**failed)
            if failed>=3:
                result['status']='cooldown'
                break
        result['updated']=datetime.now(SH).isoformat()
        _write_json(target, result)
    left=await asyncio.to_thread(missing, day, end, codes)
    if left and result['status']=='running' and (tails_only or result['received']):
        result['tail_repair']=await repair_tails(day,end,left)
        left=await asyncio.to_thread(missing, day, end, codes)
    result.update(finished=datetime.now(SH).isoformat(), missing_after=len(left), missing_codes=left)
    if result['status']=='running':
        result['status']='partial' if left else 'ready'
    _write_json(target, result)
    if not tails_only and result['received'] and result['status'] in ('ready','partial'):
        result['closing_fives']=await closing_fives(day,end,left)
        result['odd_lots']=await odd_lots(day,end,codes)
        result['finished']=datetime.now(SH).isoformat()
        _write_json(target, result)
    return {k:v for k,v in result.items() if k!='missing_codes'}


async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--max-batches',type=int,default=300)
    parser.add_argument('--delay',type=float,default=5)
    parser.add_argument('--tails-only',action='store_true')
    parser.add_argument('--odd-only',action='store_true')
    parser.add_argument('--five-only',action='store_true')
    args=parser.parse_args()
    folder=Path.home()/'.local/share/guanmai/health'
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (folder/'chart-session-fill.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            print(await sweep(min(300,max(1,args.max_batches)),max(4,args.delay),folder,
                              tails_only=args.tails_only,odd_only=args.odd_only,five_only=args.five_only))
        finally:
            await youzi.close()
            await engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
