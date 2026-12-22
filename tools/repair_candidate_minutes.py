"""Audit or repair the native minute evidence of today's actual morning candidates."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import csv
from datetime import datetime, time, timedelta
import json
import os
import sqlite3
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

SH = ZoneInfo('Asia/Shanghai')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
HISTORY_APIS = ('kline_vip_history', 'kline_history')


def save(path, data):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    temp.replace(path)


def coverage(one, end):
    first = end.replace(hour=9,minute=30,second=0,microsecond=0)
    times={r['t'][11:16]:r for r in one if r['t'][:10]==str(end.date()) and
           '09:30'<r['t'][11:16]<=end.strftime('%H:%M')}
    expected=[(first+timedelta(minutes=i)).strftime('%H:%M')
              for i in range(1,1+int((end-first).total_seconds()//60))]
    def full(slots):
        return sum(all(h in slots for h in expected[i:i+5])
                   for i in range(0,len(expected)-4,5))
    calibrated={h for h,r in times.items() if r['quality']=='calibrated'}
    return dict(minutes=len(times),calibrated=len(calibrated),complete_5m=full(times),
                calibrated_5m=full(calibrated),qty_verified=sum(times[h]['v'] is not None and times[h]['amount'] is not None
                                                              for h in calibrated),grid_minutes=len(expected),
                unverified_quantity=[h for h in sorted(calibrated) if times[h]['v'] is None or times[h]['amount'] is None],
                grid_5m=len(expected)//5,missing=[h for h in expected if h not in times],
                missing_native=[h for h in expected if h not in calibrated])


async def measure(codes, day, asof, end):
    from app.services.minute_bars import bars1_many
    by_code=await bars1_many(codes,day,asof)
    return {code:coverage(by_code[code],end) for code in codes}


def pending_segments(code, end, seen, failed):
    from app.services.quote_calibrate import missing_ranges
    for gap in missing_ranges(end, seen):
        for i in range(0,len(gap),60):
            segment=gap[i:i+60]
            if (code,segment[0],segment[-1]) not in failed:
                yield segment


async def verify(out, day, baseline):
    from app.services.data_evidence import quote_time
    from app.services.quote_calibrate import liangmai

    end = quote_time(baseline['cutoff'])
    codes = baseline['codes']
    latest = await measure(codes, day, datetime.now(SH), end)
    point_in_time = await measure(codes, day, end, end)
    events = json.loads((out / f'{day}-候选校轨-上游收件.json').read_bytes())['calls']
    reported = Counter()
    for event in events:
        start = datetime.fromisoformat(event['at']).astimezone(SH)
        if event['remote_calls']:
            reported[start.hour * 60 + start.minute, event['api']] += event['remote_calls']
    path = liangmai._attempt_budget.path
    if not path or not path.is_file():
        raise RuntimeError('未找到服务共享配额账，请核对 GUANMAI_STATE')
    by_minute = {}
    meter = {}
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        for minute in sorted({m for m, _ in reported}):
            rows = db.execute(
                'SELECT api,n FROM gateway_attempts WHERE day=? AND minute=? AND kind=?',
                (str(day), minute, 'calibration')).fetchall()
            by_minute[f'{minute//60:02}:{minute%60:02}'] = dict(rows)
            meter.update({(minute, api): n for api,n in rows})
    if any(n > meter.get(key, 0) for key,n in reported.items()):
        raise RuntimeError('实际传输回执与共享网关记录不一致')
    peak = max((sum(calls.values()) for calls in by_minute.values()), default=0)
    if peak > 60:
        raise RuntimeError(f'超出共享校轨配额，实测 {peak}/分钟')
    totals = lambda stocks: {k:sum(row[k] for row in stocks.values()) for k in
                             ('minutes','calibrated','qty_verified','complete_5m','calibrated_5m')}
    summary = dict(day=str(day), candidates=len(codes), checked_at=datetime.now(SH).isoformat(),
                   baseline=totals(baseline['before']), after=totals(latest), asof_cutoff=totals(point_in_time),
                   unverified_quantity={c:r['unverified_quantity'] for c,r in latest.items() if r['unverified_quantity']},
                   upstream_calls=sum(reported.values()), shared_meter_by_minute=by_minute, peak_per_minute=peak,
                   all_complete=all(r['minutes']==r['grid_minutes'] and r['calibrated_5m']==r['grid_5m']
                                    for r in latest.values()))
    save(out / f'{day}-校轨共享配额.json', summary)
    print(json.dumps(summary, ensure_ascii=False))
    return summary


async def run(args):
    from app.services import quote_calibrate as q
    from app.database import engine
    now=datetime.now(SH)
    day=now.date()
    end=min(now,datetime.combine(day,time(11,30),SH)).replace(second=0,microsecond=0)
    if end.time()<=time(9,30):
        raise RuntimeError('尚未形成首个早盘分钟')
    out=args.output
    out.mkdir(parents=True,exist_ok=True)
    base_file=out/(day.isoformat()+'-候选校轨-补前.json')
    if args.action=='baseline':
        if base_file.exists():
            raise RuntimeError('补前基线已存在，不能覆盖')
        calendar=await q.stored_calendar()
        if str(day) not in calendar:raise RuntimeError('当日交易日历未核验')
        codes,_=await q.candidates(end,max((d for d in calendar if d<str(day)),default=None))
        if not codes:raise RuntimeError('记录时点没有候选')
        before=await measure(codes,day,now,end)
        decision=await measure(codes,day,end,end)
        save(base_file,dict(day=str(day),observed_at=now.isoformat(),cutoff=end.isoformat(),codes=codes,
                            before=before,at_decision=decision))
        print('真实候选',len(codes),'独立分钟范围',min(r['minutes'] for r in before.values()),max(r['minutes'] for r in before.values()),
              '完整5m范围',min(r['complete_5m'] for r in before.values()),max(r['complete_5m'] for r in before.values()))
    elif args.action=='verify':
        await verify(out,day,json.loads(base_file.read_bytes()))
    else:
        await repair(args,now,day,base_file)
    await engine.dispose()


async def repair(args,now,day,base_file):
    from app.services import quote_calibrate as q
    from app.services.data_evidence import quote_time
    from app.database import engine
    from sqlalchemy import text
    import time as clock

    baseline=json.loads(base_file.read_bytes())
    if baseline['day']!=str(day):raise RuntimeError('基线日期不符')
    codes=baseline['codes']
    end=quote_time(baseline['cutoff'])
    after_path=args.output / f'{day}-候选校轨-补后.json'
    if after_path.is_file():
        previous=json.loads(after_path.read_bytes())
        if set(previous['after'])!=set(codes):
            raise RuntimeError('验收报告与基线候选池不符')
        if (args.output / previous['csv']).is_file() and (await verify(args.output,day,baseline))['all_complete']:
            print('已补齐，共享配额与本地仓复核通过，本次新增调用 0')
            return
    # Replay genuine receipts at their actual receipt timestamps first. A newly
    # downloaded historical candle always uses today's actual download timestamp.
    before_local=await measure(codes,day,now,end)
    packet_keys=['chart_intraday_1:'+c for c in codes]
    async with engine.connect() as db:
        high_id=await db.scalar(text("""SELECT max(id) FROM wb_evidence_history WHERE trade_date=:d AND status='ready'
            AND api=ANY(CAST(:keys AS text[])) AND fetched_at<=:at"""),dict(d=str(day),keys=packet_keys,at=now))
    while any(q.local_cursor.get((str(day),k),0)<(high_id or 0) for k in packet_keys):
        await q.seed_local(str(day),codes,now)
    restored=await q.restore_partitions(str(day),codes,datetime.now(SH))
    local=await measure(codes,day,datetime.now(SH),end)
    seen={c:set(q.due_minutes(end))-{datetime.combine(day,time.fromisoformat(h),SH) for h in local[c]['missing_native']} for c in codes}
    audit_file=args.output/(str(day)+'-候选校轨-上游收件.json')
    prior=json.loads(audit_file.read_text()) if audit_file.exists() else {}
    events=prior.get('calls',[])
    minute_calls=Counter()
    for event in events:
        minute_calls[datetime.fromisoformat(event['at']).astimezone(SH).strftime('%H:%M')]+=event['remote_calls']
    calls=Counter()
    stopped=None
    errors=Counter()
    cooldown={}
    no_result=set()
    clock_last=0.
    async def request(code,api,slots):
        nonlocal clock_last,stopped
        delay=clock_last+1.05-clock.monotonic()
        if delay>0:await asyncio.sleep(delay)
        stamp=datetime.now(SH)
        if stamp.date()!=day:raise RuntimeError('跨日停止补数')
        params=q.minute_request(code,api,slots)
        started=[]
        def on_attempt():
            # Meter the actual send, after waiting for the shared gateway quota.
            nonlocal clock_last
            clock_last=clock.monotonic()
            started.append(datetime.now(SH))
        try:
            result=await asyncio.wait_for(q.liangmai.chart_request(api,params,timeout=12,
                on_attempt=on_attempt,priority='calibration'),timeout=35)
        except TimeoutError:
            result=dict(ok=False,code='timeout',_meta={'remoteCalls':len(started)})
        received=datetime.now(SH)
        rows=q.repair_rows(code,api,result.get('data'),received,slots,day=day) if result.get('ok') else []
        inserted=await q.save_minutes(code,received,rows,day=day)
        for r in rows:seen[code].add(quote_time(r['minute']))
        count=len(started)
        stamp=started[0] if started else stamp
        calls[code]+=count
        minute_calls[stamp.strftime('%H:%M')]+=count
        reason='ready' if rows else ('missing_requested_minutes' if result.get('ok') else str(result.get('code')))
        err=reason if reason.isascii() and reason.replace('_','').isalnum() and len(reason)<48 else 'upstream_error'
        events.append(dict(code=code,api=api,params=params,at=stamp.isoformat(),received_at=received.isoformat(),
                           remote_calls=count,first_requested=slots[0].isoformat(),last_requested=slots[-1].isoformat(),
                           returned=len(rows),inserted=inserted,status=err,returned_minutes=[r['minute'][11:16] for r in rows]))
        if err in ('401','403','60036','token_missing','429'):
            stopped=err
        if rows:errors[api]=0
        else:
            errors[api]+=1
            if errors[api]>=2:cooldown[api]=clock.monotonic()+180
        save(audit_file,dict(day=str(day),calls=events))
        return len(rows)

    # Local restoration can fill every hole. Keep a zero-call receipt so verify
    # can still check that run and a repeated repair needs no network access.
    if not audit_file.exists():
        save(audit_file,dict(day=str(day),calls=[]))
    await q.liangmai.connect()
    try:
        queue=sorted(codes,key=lambda c:(local[c]['complete_5m'],local[c]['minutes'],c))
        while queue and sum(calls.values())<args.max_calls and not stopped:
            code=queue.pop(0)
            target=next(pending_segments(code,end,seen[code],no_result),None)
            if not target:continue
            got=0
            for api in HISTORY_APIS:
                if cooldown.get(api,0)>clock.monotonic() or sum(calls.values())>=args.max_calls:continue
                got=await request(code,api,target)
                if got or stopped:break
            if not got:no_result.add((code,target[0],target[-1]))
            if not stopped and all(cooldown.get(api,0)>clock.monotonic() for api in HISTORY_APIS):
                stopped='history_cooling'
            if got or any(pending_segments(code,end,seen[code],no_result)):
                queue.append(code)
    finally:await q.liangmai.close()
    checked=datetime.now(SH)
    after=await measure(codes,day,checked,end)
    asof=await measure(codes,day,end,end)
    total=Counter()
    for event in events:total[event['code']]+=event['remote_calls']
    columns=['代码','补前独立1分钟','补后独立1分钟','补前完整5分钟桶','补后完整5分钟桶','午前实收独立分钟','午前实收完整5分钟桶',
             '本地恢复后独立分钟','本地分区新落分钟','原生校准分钟','量额已核实原生分钟','纯原生完整5分钟桶','实际网关调用','分钟缺口','验收达标']
    csv_file=args.output/(str(day)+'-候选校轨逐股.csv')
    with csv_file.with_suffix('.pending').open('w',encoding='utf-8-sig',newline='') as dest:
        writer=csv.writer(dest);writer.writerow(columns)
        for code in codes:
            before=baseline['before'][code];cur=after[code];hist=asof[code]
            writer.writerow([code,before['minutes'],cur['minutes'],before['complete_5m'],cur['complete_5m'],hist['minutes'],hist['complete_5m'],
                local[code]['minutes'],restored.get(code,0),cur['calibrated'],cur['qty_verified'],cur['calibrated_5m'],total[code],
                '|'.join(cur['missing']),'是' if cur['minutes']>=95 and cur['complete_5m']>=18 else '否'])
    csv_file.with_suffix('.pending').replace(csv_file)
    count=lambda facts:sum(r['minutes']>=95 and r['complete_5m']>=18 for r in facts.values())
    result=dict(day=str(day),checked_at=checked.isoformat(),window='09:30–11:30',minute_ends=120,bucket_ends=24,
            quantity_basis='5分钟桶必须覆盖5个不同结束标签。单凭一根原生5m不充作5条1m。',
            time_basis='找回带id原包使用原收件时间。本次分区读取和网关回执以本次真实时间记录。午前栏只认11:30当时已收到。',
            candidates=len(codes),passed_before=count(baseline['before']),passed_after=count(after),
            upstream_calls=sum(total.values()),calls_per_clock_minute=dict(minute_calls),stopped=stopped,
            partial=[c for c in codes if after[c]['minutes']<95 or after[c]['complete_5m']<18],
            local_native_written=restored,before_run=before_local,after_local=local,after=after,at_decision=asof,
            actual_attempts_per_code=dict(total),csv=csv_file.name)
    save(args.output/(str(day)+'-候选校轨-补后.json'),result)
    print('候选',len(codes),'已达标',count(after),'上游',sum(total.values()),'本次停止条件',stopped,flush=True)


if __name__=='__main__':
    parse=argparse.ArgumentParser(description=__doc__)
    parse.add_argument('action',choices=('baseline','repair','verify'))
    parse.add_argument('--output',type=Path,required=True)
    parse.add_argument('--max-calls',type=int,default=180,help='本次全部证券请求次数上限')
    a=parse.parse_args()
    load_dotenv(Path.home()/'.config/guanmai/runtime.env')
    socket_dir=Path(os.environ.get('PG_HOST',''))
    if socket_dir.name=='socket' and (socket_dir.parent/'gateway_budget.sqlite3').is_file():
        os.environ.setdefault('GUANMAI_STATE',str(socket_dir.parent))
    asyncio.run(run(a))
