"""After-close acquisition using the existing rate-limited gateway and local warehouses."""
import asyncio
import csv
import hashlib
import sqlite3
from datetime import date, datetime
import json
import os
from pathlib import Path
import sys
import tempfile

from sqlalchemy import text
from app.database import engine
from app.chart_feed.models import BarBatch
from app.chart_feed.store import ParquetStore
from app.liangmai.client import liangmai
from app.liangmai.contracts import INDEX_MINUTE_REASON, MINUTE_DISABLED_INDEX
from app.liangmai.parsing import records
from app.services import quote_calibrate as cal
from app.services.data_evidence import SH, quote_time

INDICES=('000001.SH','399001.SZ','399006.SZ')
STATE=Path.home()/'.local/share/guanmai'
ROOT=Path(__file__).resolve().parents[3]


def output(day):
    folder=Path.home()/'下载'/('观脉8899-收盘补数-'+day.replace('-',''))
    folder.mkdir(exist_ok=True,parents=True)
    return folder


def save(path,data):
    path.parent.mkdir(exist_ok=True,parents=True)
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as f:
        json.dump(data,f,default=str,ensure_ascii=False,indent=2)
    os.replace(f.name,path)


async def scope(day,days):
    end=quote_time(day+' 15:00:00')
    pool,_=await cal.candidates(end,max(d for d in days if d<day))
    async with engine.connect() as conn:
        holds=(await conn.execute(text("""SELECT p->>'code' FROM wb_sim_account,
             LATERAL jsonb_array_elements(state->'positions') p WHERE id=1 AND coalesce(p->>'closed_at','')=''"""))).scalars().all()
    return list(dict.fromkeys([*(cal.full_symbol(c) for c in [*pool,*holds]),*INDICES]))


async def close_minutes(day,days):
    symbols=await scope(day,days)
    bars=ParquetStore()
    indices=ParquetStore(STATE/'warehouse/index_bars')
    out=output(day)
    results={}
    lock=asyncio.Semaphore(4)
    async def symbol(full):
        async with lock:
            index=full in INDICES
            code=full[:6]
            store=indices if index else bars
            report=[]
            for freq in (1,5):
                ranges=[('0930','1030'),('1030','1130'),('1300','1400'),('1400','1500')] if freq==1 else [('0930','1500')]
                for start,end in ranges:
                    api='idx_bars_history' if index else ('kline_history' if freq==5 else 'kline_vip_history')
                    base=day.replace('-','')
                    params={'index_full' if index else 'full_code':full,'interval':str(freq),'lt':60 if freq==1 else 48,
                           'st':base+start+'00','et':base+end+'00'}
                    if not index:params['cq']='n'
                    receipt=out/'收件'/full/(str(freq)+'-'+start+'.json')
                    if receipt.exists():
                        old=json.loads(receipt.read_bytes())
                        if old.get('complete'):
                            existing=await asyncio.to_thread(store.read_frequency,code,day,f'{freq}m')
                            stamps={r['time'][11:16].replace(':','') for r in existing
                                    if start<r['time'][11:16].replace(':','')<=end and r.get('source') in
                                    ('idx_bars_history','index_bars_history','kline_vip_history','kline_history')}
                            if len(stamps)==(60 if freq==1 else 48):
                                report.append(old)
                                continue
                    trials=json.loads(receipt.read_bytes()).get('trials',[]) if receipt.exists() else []
                    if index and freq==1 and full in MINUTE_DISABLED_INDEX:
                        existing=await asyncio.to_thread(store.read_frequency,code,day,'1m')
                        stamps={v['time'][11:16].replace(':','') for v in existing if v.get('source') in ('idx_bars_history','index_bars_history')
                                and start<v['time'][11:16].replace(':','')<=end}
                        complete=len(stamps)==60
                        meta=dict(symbol=full,period=freq,start=start,end=end,rows=len(stamps),complete=complete,
                                  status='local' if complete else 'disabled',reason=INDEX_MINUTE_REASON,trials=trials)
                        save(receipt,meta)
                        report.append(meta)
                        if not complete:
                            await cal.record_gap('close_minutes',f'{day}:{full}:{freq}:{start}',INDEX_MINUTE_REASON,backfillable=False)
                        continue
                    apis=[api,'kline_history'] if not index and freq==5 else [api]
                    rows=[]
                    for api in apis:
                        if api=='kline_history':params['lt']=60
                        stamp=datetime.now(SH)
                        while True:
                            result=await liangmai.chart_request(api,params,timeout=35,on_attempt=lambda:None,priority='calibration')
                            meta=result.get('_meta') or {}
                            if str(result.get('code'))!='429' or meta.get('remoteCalls')!=0:
                                break
                            await asyncio.sleep(max(2,min(65,float(meta.get('retryAfterSeconds') or 15))))
                            stamp=datetime.now(SH)
                        received=datetime.now(SH)
                        raw=records(result.get('data')) if result.get('ok') else []
                        trials.append(dict(api=api,start=stamp.isoformat(),received=received.isoformat(),code=result.get('code'),raw=len(raw),calls=result.get('_meta',{}).get('remoteCalls')))
                        valid=cal.normalized_minutes(code,[dict(b,interval='1') for b in raw if str(b.get('interval',freq))==str(freq)],api,received,latest_only=False,day=day)
                        rows=[v for v in valid if v['minute'][:10]==day and start<v['minute'][11:16].replace(':','')<=end and int(v['minute'][14:16])%freq==0]
                        if rows:break
                    if rows:
                        if freq==1 and not index:await cal.save_minutes(code,received,rows,day=day)
                        series=[dict(code=code,date=day,time=v['minute'][:19].replace('T',' '),frequency=f'{freq}m',source=api,open=v['open'],high=v['high'],low=v['low'],close=v['price'],volume_lots=v['volume_lots'],amount_yuan=v['amount']) for v in rows]
                        await asyncio.to_thread(store.upsert,BarBatch(code,f'{freq}m',series,{'observed_at':received.isoformat()}))
                    meta=dict(symbol=full,period=freq,start=start,end=end,rows=len(rows),complete=len(rows)==(60 if freq==1 else 48),trials=trials)
                    save(receipt,meta);report.append(meta)
                    if not meta['complete']:
                        await cal.record_gap('close_minutes',f'{day}:{full}:{freq}:{start}',
                            f"{len(rows)} verified rows; wire code {trials[-1]['code']}",attempted_at=received)
                    else:
                        async with engine.begin() as conn:
                            await conn.execute(text("DELETE FROM data_gaps WHERE dataset='close_minutes' AND key=:key"),
                                               {'key':f'{day}:{full}:{freq}:{start}'})
            results[full]=report
    await liangmai.connect()
    try:
        await asyncio.gather(*(symbol(s) for s in symbols))
    finally:await liangmai.close()
    save(out/'分钟段拉调用账.json',results)
    with (out/'候选48桶表.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['证券','原生分钟','原生五分钟','五个原生分钟完整的桶'])
        for full in symbols:
            store=indices if full in INDICES else bars
            def ends(freq):
                return {v['time'][11:16] for v in store.read_frequency(full[:6],day,f'{freq}m') if v.get('source') in ('kline_vip_history','idx_bars_history','index_bars_history','kline_history')}
            one=ends(1);five=ends(5)
            grid=cal.due_minutes(quote_time(day+' 15:00:00'))
            count=sum(all(t.strftime('%H:%M') in one for t in grid[i:i+5]) for i in range(0,240,5))
            w.writerow([full,len(one & {t.strftime("%H:%M") for t in grid}),len(five),count])
    from app.services.minute_continuity import materialize
    await materialize(quote_time(day+' 09:30:00'),quote_time(day+' 14:59:00'),datetime.now(SH),native=True)
    await verify_fives(day,symbols,out)
    print('分钟验收',len(symbols),out/'候选48桶表.csv',flush=True)


async def daily_indices(day):
    from app.services.daily_warehouse import inspect
    store = ParquetStore(STATE / 'warehouse/index_bars')
    await liangmai.connect()
    try:
        coverage = {}
        for full in INDICES:
            stamp = datetime.now(SH)
            packet = await liangmai.chart_request('idx_bars_history', dict(index_full=full,
                interval='d', st=day.replace('-',''), et=day.replace('-',''), lt=1),
                priority='calibration', timeout=35, on_attempt=lambda: None)
            checked = inspect(packet.get('data'), [day], day, day)
            values = [dict(code=full[:6], date=day, time=day+' 15:00:00', frequency='1d', source='idx_bars_history',
                       open=r['o'], high=r['h'], low=r['l'], close=r['c'], amount_yuan=r['a'])
                      for r in checked['items'] if r['t']==day]
            if values:
                await asyncio.to_thread(store.upsert, BarBatch(full[:6],'1d',values,{'observed_at':stamp.isoformat()}))
            coverage[full] = dict(rows=len(values),code=packet.get('code'),at=stamp.isoformat())
        save(output(day)/'指数日线.json',coverage)
    finally:
        await liangmai.close()


async def history_backfill(day, days):
    from scripts.backfill_local_history import directory, window_directory
    pool = [s[:6] for s in await scope(day,days) if s not in INDICES]
    market = sorted(await directory(day))
    prior = max(d for d in days if d<day)
    out = output(day)
    progress = out/'processed_codes.json'
    state = json.loads(progress.read_bytes()) if progress.exists() else {}
    from app.services import daily_warehouse as daily
    from app.services.history_repair import DAILY
    repair_root=Path(os.environ.get('GUANMAI_HISTORY_REPAIR_ROOT',daily.ROOT/'history_repair'))
    stages=[('探针',prior,day,pool[:2]),('候选和持仓',prior,day,pool),('最近两日',prior,day,market)]
    if day >= '2026-11-30':
        _,_,historical = await window_directory('2026-09-22','2026-11-30')
        # Include delisted members from the original period. Today's additions
        # absent from all dated rosters are recorded as unresolved individually.
        stages.append(('历史','2026-09-22','2026-11-30',sorted(set(market)|historical)))
    unresolved = set()
    # Retry isolated failures after traversing the rest of the queue. Durable job
    # rows, rather than this reporting checkpoint, own retry limits and raw receipts.
    for sweep in range(3):
        deferred=[]
        for stage,start,end,codes in stages:
            if stage=='最近两日' and sweep==0:
                await daily_indices(day)
            done=set(state.get(stage,[]))
            exhausted=set(state.get('_exhausted',{}).get(stage,[]))
            # A previous failure is never proof of coverage. Keep receipts and
            # retry policy in the repair store, not in this reporting cursor.
            done.difference_update(exhausted)
            pending=[c for c in codes if c not in done and (stage,c) not in unresolved]
            for i in range(0,len(pending),100):
                current=datetime.now(SH)
                if current.date().isoformat()!=day and current.strftime('%H:%M')>='08:59':
                    return
                batch=pending[i:i+100]
                process=await asyncio.create_subprocess_exec(sys.executable,str(ROOT/'scripts/backfill_local_history.py'),
                    'daily','--start',start,'--end',end,'--codes',','.join(batch),'--run','--refetch-incomplete')
                if await process.wait():
                    raise RuntimeError(f'{stage} 日线任务退出异常')
                suffix=hashlib.sha256(','.join(sorted(batch)).encode()).hexdigest()[:12]
                result=json.loads((repair_root/'reports'/f'{DAILY}_{start}_{end}_{suffix}.json').read_bytes())
                with sqlite3.connect((repair_root/'progress.sqlite3').resolve().as_uri()+'?mode=ro',uri=True) as db:
                    jobs={c:(status,retry) for c,status,retry in db.execute(
                        'SELECT code,status,retry_at FROM jobs WHERE dataset=? AND start=? AND end=?',(DAILY,start,end))}
                for code in batch:
                    status,retry=jobs.get(code,('pending',''))
                    if status=='unknown_symbol':
                        unresolved.add((stage,code))  # Memo for this run only; never put in completed checkpoint.
                    elif status in ('complete','not_applicable'):
                        done.add(code)
                        exhausted.discard(code)
                    elif status=='exhausted':
                        unresolved.add((stage,code))
                        exhausted.add(code)
                    else:
                        deferred.append(datetime.fromisoformat(retry) if retry else current)
                state.setdefault('_exhausted',{})[stage]=sorted(exhausted)
                state[stage]=sorted(done)
                save(progress,state)
                await asyncio.to_thread(write_daily_coverage,day,prior,market,pool,out)
                if result['stop'] not in ('finished','chunk_limit'):
                    raise RuntimeError(f"{stage} 暂停：{result['stop']}；已保存断点")
        if not deferred or sweep==2:
            break
        await asyncio.sleep(max(1,(max(deferred)-datetime.now(SH)).total_seconds()))


async def preopen_check(day,days):
    from app.services import daily_warehouse as daily
    previous = max(d for d in days if d<day)
    from scripts.backfill_local_history import directory
    market = await directory(previous)
    with sqlite3.connect((daily.ROOT/'daily_unified.sqlite3').resolve().as_uri()+'?mode=ro',uri=True) as db:
        covered={c for c, in db.execute("""SELECT code FROM series WHERE adjustment='f' AND json_extract(payload,'$[#-1].t')=?
            UNION SELECT code FROM series_windows WHERE json_extract(payload,'$[#-1].t')=?""",(previous,previous))}
    async with engine.connect() as conn:
        # Physical arrival audit counts repeat/backfill; these counts cannot establish fresh coverage.
        rows,minutes=(await conn.execute(text("""SELECT count(*),count(DISTINCT minute) FROM wb_market_minute
            WHERE trade_date=:day AND ((minute AT TIME ZONE 'Asia/Shanghai')::time >= TIME '09:30' AND
            (minute AT TIME ZONE 'Asia/Shanghai')::time < TIME '11:30' OR
            (minute AT TIME ZONE 'Asia/Shanghai')::time >= TIME '13:00' AND
            (minute AT TIME ZONE 'Asia/Shanghai')::time < TIME '15:00')"""),
            dict(day=date.fromisoformat(previous)))).one()
    base=previous.replace('-','')
    probes={}
    from scripts.backfill_local_history import listed_codes
    from app.services.workbench import save_evidence
    await liangmai.connect()
    try:
        # basic_stock_list is current-only. Never write this response to yesterday's roster.
        roster=await liangmai.chart_request('basic_stock_list',{},priority='calibration',timeout=35,on_attempt=lambda:None)
        current=listed_codes(roster.get('data')) if roster.get('ok') else set()
        reported_total = (roster.get('data') or {}).get('total') if isinstance(roster.get('data'),dict) else None
        received_rows = len(records(roster.get('data')))
        complete = bool(current) and (reported_total is None or str(reported_total)==str(received_rows))
        if complete:
            await save_evidence('basic_stock_list',day,roster)
        probes['basic_stock_list']=dict(code=roster.get('code'),rows=len(current) if complete else 0,date=day,
                                        received=received_rows,reported_total=reported_total,
                                        added=sorted(current-market) if complete else [],
                                        removed=sorted(market-current) if complete else [])
        for api,params in [
            ('kline_history',dict(full_code='600198.SH',interval='5',cq='n',lt=48,st=base+'093000',et=base+'150000')),
            ('kline_vip_history',dict(full_code='600198.SH',interval='1',cq='n',lt=60,st=base+'140000',et=base+'150000')),
            ('market_quote_multi',dict(stock_codes='600198'))]:
            result=await liangmai.chart_request(api,params,timeout=35,on_attempt=lambda:None,priority='calibration')
            probes[api]={'code':result.get('code'),'rows':len(records(result.get('data')))}
    finally:
        await liangmai.close()
    healthy = len(covered & market)>=.9*len(market) and minutes>=238 and all(v['rows'] for v in probes.values())
    save(STATE/'health/preopen.json',dict(ok=bool(healthy),day=day,previous=previous,at=datetime.now(SH),
        daily_covered=len(covered & market),universe=len(market),minutes=minutes,minute_rows=rows,probes=probes))
    if not healthy:
        raise RuntimeError('日线覆盖、分钟密度或上游探针未达标')


def write_daily_coverage(day,prior,market,pool,out):
    """Report each symbol against the target session, not only the series maximum."""
    from app.services import daily_warehouse as daily
    from app.services.history_repair import atomic_file
    dbfile=daily.ROOT/'daily_unified.sqlite3'
    with sqlite3.connect(dbfile.resolve().as_uri()+'?mode=ro',uri=True) as db:
        rows=db.execute("""SELECT code,payload FROM series WHERE adjustment='f' UNION ALL SELECT code,payload FROM series_windows WHERE json_extract(payload,'$[#-1].t') >= ?""",(prior,))
        presence={}
        for code,raw in rows:
            bars=json.loads(raw)
            valid=daily.inspect([r for r in bars if r.get('t') in (prior,day)],[prior,day],prior,day)
            presence.setdefault(code,set()).update(r['t'] for r in valid['items'])
    target=out/'日线覆盖表.csv'
    with atomic_file(target) as temporary, temporary.open('w',newline='',encoding='utf-8-sig') as f:
        writer=csv.writer(f)
        writer.writerow(['代码','范围',prior,day])
        for code in market:
            dates=presence.get(code,set())
            writer.writerow([code,'候选或持仓' if code in pool else '全市场',int(prior in dates),int(day in dates)])
        store=ParquetStore(STATE/'warehouse/index_bars')
        for code in INDICES:
            writer.writerow([code,'指数',*(int(store._path(code[:6],d,'1d').is_file()) for d in (prior,day))])
    counts={d:sum(d in presence.get(c,set()) for c in market) for d in (prior,day)}
    save(out/'日线覆盖摘要.json',dict(at=datetime.now(SH),total=len(market),verified=counts,
        pool_total=len(pool),pool_verified=sum(day in presence.get(c,set()) for c in pool)))


async def verify_fives(day,symbols,out):
    """Compare OHLC on matched native endpoints. Unavailable inputs stay explicit."""
    from math import isclose
    from app.services.history_repair import atomic_file
    grid=cal.due_minutes(quote_time(day+' 15:00:00'))
    checks=[]
    for full in symbols:
        store=ParquetStore(STATE/'warehouse/index_bars') if full in INDICES else ParquetStore()
        def actual(freq):
            return {r['time'][11:16]:r for r in store.read_frequency(full[:6],day,freq)
                    if r['source'] in ('idx_bars_history','index_bars_history','kline_vip_history','kline_history')}
        minutes,fives=await asyncio.gather(asyncio.to_thread(actual,'1m'),asyncio.to_thread(actual,'5m'))
        for start in range(0,240,5):
            labels=[t.strftime('%H:%M') for t in grid[start:start+5]]
            missing=[k for k in labels if k not in minutes]
            native=fives.get(labels[-1])
            status='gappy' if missing or not native else 'verified'
            if status=='verified':
                sample=[minutes[k] for k in labels]
                values=dict(open=sample[0]['open'],close=sample[-1]['close'],
                            high=max(r['high'] for r in sample),low=min(r['low'] for r in sample))
                if any(not isclose(native[k],v,abs_tol=0.00001) for k,v in values.items()):
                    status='ohlc_mismatch'
            checks.append([full,labels[-1],status,','.join(missing),int(native is not None)])
    with atomic_file(out/'五分钟交叉核验.csv') as tmp,tmp.open('w',newline='',encoding='utf-8-sig') as stream:
        w=csv.writer(stream)
        w.writerow(['证券','收盘时点','核验状态','缺少的分钟','收到原生5m'])
        w.writerows(checks)
