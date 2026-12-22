"""Repair native historical minutes with the production collector writer and shared gateway."""
import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import date, datetime, time
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import subprocess
from tempfile import NamedTemporaryFile
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'backend'),str(ROOT)]
from dotenv import load_dotenv
load_dotenv(Path.home()/'.config/guanmai/runtime.env')
if 'GUANMAI_STATE' in os.environ:
    os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))

from sqlalchemy import text
from app.chart_feed.liangmai_mapping import normalize_liangmai_session
from app.chart_feed.store import ParquetStore
from app.datahub.backfill import fetch_history
from app.database import engine
from app.liangmai.client import liangmai
from app.liangmai.parsing import records
from app.market_hours import time_grid
from app.services.data_evidence import SH, quote_time
from app.services.five_day_chart import bars_by_day, session_rows
from app.services.quote_calibrate import full_symbol
from scripts.backfill_local_history import dated_directory

DEFAULT = Path.home()/'.local/share/guanmai/warehouse/minute_repair'
NATIVE = {'kline_history','kline_vip_history','market_bj_kline','quote_bars_history'}
HOURS = [('09:31','10:30'),('10:31','11:30'),('13:01','14:00'),('14:01','15:00')]

def atomic(path,obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as fp:
        json.dump(obj,fp,ensure_ascii=False,default=str,separators=(',',':'))
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(fp.name,path)

def read(path,default=None):
    return json.loads(path.read_bytes()) if path.exists() else default

def now():
    return datetime.now(SH)

async def scope(days,stage):
    if stage!='pool':
        output={}
        for day in days:
            directory_day, listed=await dated_directory(day)
            output[day]={'directory_as_of':str(directory_day),'codes':sorted(listed)}
        return output
    # Active holdings and as-of holdings are distinct. Settlement valuation maps use codes as keys.
    async with engine.connect() as conn:
        positions=(await conn.execute(text("SELECT state->'positions' FROM wb_sim_account WHERE id=1"))).scalar_one()
        last_signals=await conn.scalar(text("SELECT max(trade_date) FROM wb_paper_signals WHERE trade_date<=:day"),{'day':now().date().isoformat()})
        settle=await conn.scalar(text("SELECT payload->'valuation_checks' FROM wb_sim_days WHERE day='2026-12-09'"))
        settlement={str(k) for check in (settle or {}).values() if isinstance(check,dict) for k in check if re.fullmatch(r'\d{6}',str(k))}
        orders=await conn.scalar(text("SELECT state->'orders' FROM wb_sim_account WHERE id=1"))
        settlement.update(p['code'] for p in orders if str(p.get('at',''))[:10]=='2026-12-09')
        output={}
        for day in days:
            current=list((await conn.execute(text("SELECT DISTINCT code FROM wb_paper_signals WHERE trade_date=:day"),{'day':last_signals})).scalars())
            historical=list((await conn.execute(text("SELECT DISTINCT code FROM wb_paper_signals WHERE trade_date=:day"),{'day':day})).scalars())
            active={p['code'] for p in positions if not p.get('closed_at')}
            held={p['code'] for p in positions if str(p.get('buy_day') or p.get('bought_at',''))[:10]<=day and (not p.get('closed_at') or p['closed_at'][:10]>=day)}
            codes=set(current)|set(historical)|settlement|active|held
            output[day]=dict(recent_candidate_day=last_signals,recent_candidates=sorted(current),historical_candidates=sorted(historical),
                             active_holdings=sorted(active),holdings_on_day=sorted(held),settled_1209=sorted(settlement),codes=sorted(codes))
        return output

def checked(store,code,day,interval):
    rows=store.read_frequency(code,day,f'{interval}m')
    grid=set(time_grid(interval))
    return {r['time'][11:16]:r for r in rows if r['source'] in NATIVE and r['time'][:10]==day
            and r['time'][11:16] in grid and 0<(r.get('low') or 0)<=min(r['open'],r['close'])<=max(r['open'],r['close'])<=r['high']}

def windows(interval,missing):
    if interval==5:
        return [('09:30','15:00',60)] if missing else []
    plan=[]
    for start,end in HOURS:
        if any(start<=s<=end for s in missing):
            plan.append((start,end,60))
    if '09:30' in missing:
        plan.append(('09:30','09:30',1))
    return plan

def normalize(data,code,day,interval,start,end,api,at):
    # Verify every source identity supplied; a symbol-bound reply may omit the identity.
    samples=defaultdict(list)
    for r in records(data):
        if any(str(r[k]).split('.')[0]!=code for k in ('code','full_code','ts_code','dm') if r.get(k)):
            continue
        t=quote_time(r.get('t'))
        if (t and t.date().isoformat()==day and start<=t.strftime('%H:%M')<=end
            and r.get('cq','n')=='n' and str(r.get('interval',interval))==str(interval)):
            samples[t].append(r)
    # A conflicting duplicate cannot establish a price. Identical rows count once.
    selected=[group[0] for group in samples.values()
              if len({tuple(str(r.get(k)) for k in ('o','h','l','c','v','a')) for r in group})==1]
    by_time=bars_by_day(selected,[day],interval,at)[day]
    s=session_rows(day,by_time,interval,at,None,None)
    s['source']=api
    return normalize_liangmai_session(code,day,{'days':[s]},now=at)

def opening_pause_seconds(at):
    # Keep the 40 non-snapshot opening permits for live collection. Enter two minutes
    # early to drain any already queued HTTP call (gateway deadline is 65 seconds).
    if at.weekday()<5 and '09:28'<=at.strftime('%H:%M')<'10:00':
        return (datetime.combine(at.date(),time(10),SH)-at).total_seconds()
    return 0


async def fetch_archive(api,params):
    while delay:=opening_pause_seconds(now()):
        await asyncio.sleep(min(delay,60))
    return await fetch_history(api,params)


async def repair(store,code,day,interval,fetch=fetch_archive):
    grid=set(time_grid(interval))
    before=await asyncio.to_thread(checked,store,code,day,interval)
    needed=grid-before.keys()
    attempts=[]
    prefix=day.replace('-','')
    for start,end,limit in windows(interval,needed):
        api='kline_vip_history' if interval==1 else 'kline_history'
        params=dict(full_code=full_symbol(code),cq='n',interval=str(interval),lt=limit,
                    st=prefix+start.replace(':','')+'00',et=prefix+end.replace(':','')+'00')
        # 5分钟只有 kline_history 一条通道（官方目录里旧的 quote_bars_history 并不存在），
        # 单腿重试即可：lt=60 覆盖整日 48 根，缺的下一轮 pass 继续补。
        for api,wire in [(api,params)]:
            for attempt in range(4):
                at=now()
                clock=monotonic()
                try:
                    response=await fetch(api,wire)
                    meta=response.get('_meta',{})
                    batch=normalize(response.get('data'),code,day,interval,start,end,api,at) if response.get('ok') else None
                    if batch and batch.rows:
                        # Verified local bars win; real bars may replace older sampled prices.
                        batch.rows=[r for r in batch.rows if r['time'][11:16] in needed]
                        if batch.rows:
                            await asyncio.to_thread(store.upsert,batch)
                            needed.difference_update(r['time'][11:16] for r in batch.rows)
                    count=len(batch.rows) if batch else 0
                    receipt=dict(at=at.isoformat(),api=api,st=wire['st'],et=wire['et'],lt=wire['lt'],
                                 rows=count,remote_calls=meta.get('remoteCalls'),result=response.get('code'),
                                 budget_scope=meta.get('budgetScope'),retry_after=meta.get('retryAfterSeconds'),
                                 seconds=round(monotonic()-clock,2))
                except (OSError,ValueError,TimeoutError) as exc:
                    receipt=dict(at=at.isoformat(),api=api,st=wire['st'],et=wire['et'],lt=wire['lt'],
                                 rows=0,remote_calls=None,result=type(exc).__name__,seconds=round(monotonic()-clock,2))
                attempts.append(receipt)
                if str(receipt['result']) not in ('429','60036') or attempt==3:
                    break
                await asyncio.sleep(max(1,float(receipt.get('retry_after') or 2**attempt))+.1)
            if not any(start<=s<=end for s in needed):
                break
    verified=await asyncio.to_thread(checked,store,code,day,interval) if attempts else before
    missing=sorted(grid-verified.keys())
    return dict(code=code,day=day,interval=interval,before=len(before),after=len(verified),last=max(verified,default=None),
                source_counts=dict(Counter(r['source'] for r in verified.values())),missing_times=missing,complete=not missing,attempts=attempts)

async def run(stage,days,root,*,plan_only=False,limit=0,launch_day=None):
    if any(d>=now().date().isoformat() for d in days):
        raise ValueError('仅接受已结束的历史日期')
    interval=5 if stage=='market5' else 1
    lane=root/('_'.join(days))/stage
    lane.mkdir(parents=True,exist_ok=True)
    with (lane/'job.lock').open('a') as lease:
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        universe=read(lane/'scope.json')
        if universe is None:
            universe=await scope(days,stage)
            atomic(lane/'scope.json',universe)
        if any(not universe[day]['codes'] for day in days):
            raise ValueError('范围没有可核验的证券，不能建立进度')
        pairs=[(day,c) for day in days for c in universe[day]['codes']]
        receipts=lane/'receipts'
        saved={p.stem:read(p) for p in receipts.glob('*.json')}
        keys={f'{d}_{c}' for d,c in pairs}
        store=ParquetStore()
        def partition_version(day,code):
            try:
                stat=store._path(code,day,f'{interval}m').stat()
                return [stat.st_ino,stat.st_size,stat.st_mtime_ns]
            except FileNotFoundError:
                return None
        completed={k for k,r in saved.items() if k in keys and r['complete'] and
                   r.get('partition_version') and partition_version(*k.split('_'))==r['partition_version']}
        pending=sorted(keys-completed)
        def progress():
            atomic(lane/'checkpoint.json',dict(stage=stage,interval=interval,at=now().isoformat(),codes_done=sorted(completed),
                pending=sorted(keys-completed),tasks_total=len(keys),completed=len(completed),batch_size=300,
                receipt_directory=str(receipts),target_per_day=len(time_grid(interval))))
        progress()
        if plan_only:return lane
        if stage!='pool':
            start='15:35' if stage=='market5' else '21:00'
            # Named historical campaign: restarting after its launch date also resumes overnight.
            if not launch_day:
                raise ValueError('全市场批次须指定首个获准的启动日')
            earliest=date.fromisoformat(launch_day).isoformat()
            if now().strftime('%Y-%m-%d %H:%M')<earliest+' '+start:
                raise ValueError(f'该批次未到启动时点 {start}')
        async def one(key):
            d,c=key.split('_')
            row=await repair(store,c,d,interval)
            row['partition_version']=partition_version(d,c)
            prev=saved.get(key,{})
            row['initial_before']=prev.get('initial_before',row['before'])
            row['attempts']=prev.get('attempts',[])+row['attempts']
            atomic(receipts/(key+'.json'),row)
            if row['complete']:completed.add(key)
            return row
        queue=pending[:limit] if limit else pending
        # Subsequent activations resume a bounded campaign; long-running market batches pause
        # during weekday live hours, and fetch_history separately yields to the actual daily lock.
        def in_window():
            current=now()
            if stage=='pool' or current.weekday()>=5:
                return True
            hm=current.strftime('%H:%M')
            return hm<'08:00' or hm>=('15:35' if stage=='market5' else '21:00')
        try:
            for start in range(0,len(queue),5):
                if not in_window():
                    print('盘前暂停，待下一次错峰定时任务续跑',flush=True)
                    break
                results=await asyncio.gather(*(one(k) for k in queue[start:start+5]))
                if stage=='pool' or (start+5)%300==0:
                    progress()
                    print(json.dumps(dict(stage=stage,checked=start+len(results),planned=len(queue),completed=len(completed))),flush=True)
        finally:
            progress()
    return lane

def retire_if_complete(stage,lane):
    checkpoint=read(lane/'checkpoint.json')
    if stage not in ('market1','market5') or not checkpoint or not checkpoint['tasks_total']:
        return False
    if checkpoint['pending'] or checkpoint['completed']!=checkpoint['tasks_total']:
        return False
    timer=f'guanmai-minute-archive-{stage}.timer'
    subprocess.run(['systemctl','--user','disable','--now',timer],check=True)
    atomic(lane/'retired.json',dict(at=now().isoformat(),timer=timer,verified=checkpoint['completed']))
    return True

def cli():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('stage',choices=['pool','market5','market1'])
    ap.add_argument('--days',nargs='+',default=['2026-12-08','2026-12-09'])
    ap.add_argument('--root',type=Path,default=DEFAULT)
    ap.add_argument('--plan-only',action='store_true')
    ap.add_argument('--limit',type=int,default=0)
    ap.add_argument('--launch-day',help='全市场任务获准的首个启动日')
    ap.add_argument('--retire-timer',action='store_true',help='全部股票日逐只核实后关闭本批定时器')
    args=ap.parse_args()
    async def entry():
        try:
            await liangmai.connect()
            lane=await run(args.stage,args.days,args.root,plan_only=args.plan_only,limit=args.limit,launch_day=args.launch_day)
            print(lane)
            if args.retire_timer and not args.plan_only:
                retire_if_complete(args.stage,lane)
        finally:
            await liangmai.close()
            await engine.dispose()
    asyncio.run(entry())

if __name__=='__main__':cli()
