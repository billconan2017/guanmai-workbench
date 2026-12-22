"""Standalone collection schedule. Invoked by a local systemd timer, never Hermes."""
from datetime import datetime
from sqlalchemy import text
from app.database import engine
from app.services.data_evidence import SH
from app.services import workbench as wb
from app.liangmai.parsing import source_date

SCHEDULE = [
 ('09:26', 'pre', '竞价截面'), ('11:30','valuation','午间持仓估值核对'),
 ('15:00','valuation','收盘持仓估值核对'), ('15:45', 'review', '收盘复盘'),
 ('17:30', 'review', '盘后补齐'), ('20:30', 'review', '晚间补齐'),
 ('22:00', 'review', '最终补齐'),
]

def slots(now):
    """No replay of missed real-time signals. EOD may catch up to the latest slot."""
    if now.weekday() >= 5: return []
    hm=now.strftime('%H:%M')
    if '09:26' <= hm < '09:30': return [('09:26','pre'),('09:26','paper')]
    if '09:30' <= hm <= '11:30' or '13:00' <= hm <= '15:00':
        minute=now.minute-now.minute%5
        live=[(now.strftime('%H:%M'),'paper_live')] if '09:35'<=hm<='10:00' and (now.minute%2==1 or hm=='10:00') else []
        bucket=f'{now.hour:02d}:{minute:02d}'
        # The morning native bars consistently arrived after the first minute
        # following the boundary. Keep the same once-per-bucket request budget.
        elapsed=(now.minute-minute)*60+now.second
        native_due=not ('09:35'<=hm<'11:30') or elapsed>=90
        return live+[(bucket,'live')]+([(bucket,'intraday')] if native_due else [])+[(hm,'watchquote')]
    due=[(t,s) for t,s,_ in SCHEDULE if s=='review' and t<=hm]
    return [(due[-1][0],stage) for stage in ('review','paper','intraday','history')] if due else []

def shortlist(rows):
    codes=[];industries={}
    for r in rows:
        if r['score'] is None or r['in_pool'] or r['pct_chg'] is None or not 0<=r['pct_chg']<=7 or 'ST' in r['name'].upper() or '退' in r['name']:continue
        industry=r.get('industry') or '未归类'
        if industries.get(industry,0)>=2:continue
        codes.append(r['code']);industries[industry]=industries.get(industry,0)+1
        if len(codes)==5:break
    return codes

def intraday_codes(account, day, selected, watch, limit=20, *, rotation=0):
    held = [p['code'] for p in account.get('positions',[]) if not p.get('closed_at')]
    traded = [o['code'] for o in account.get('orders',[]) if o['at'][:10]==day]
    priority=list(dict.fromkeys([*held,*traded]))[:limit]
    candidates=[c for c in dict.fromkeys(selected) if c not in priority]
    width=limit-len(priority)
    if width and len(candidates)>width:
        # A native response includes the previous bars. Rotate this fixed-size
        # slice so a candidate at the end of the code list also gets its turn.
        start=(rotation*width)%len(candidates)
        candidates=candidates[start:]+candidates[:start]
    return list(dict.fromkeys([*priority,*candidates,*watch]))[:limit]


def rotating_watch_codes(selected, observation, minute, limit=20):
    selected=list(dict.fromkeys(selected))[:limit]
    remaining=list(dict.fromkeys(c for c in observation if c not in selected))
    width=limit-len(selected)
    if not remaining or not width:return selected
    start=(minute*width)%len(remaining)
    return selected+(remaining[start:]+remaining[:start])[:width]

def retry_needed(stage,status,results):
    if status=='failed':return True
    if status!='done':return False
    if stage in ('history','intraday'):
        return any(r.get('status') in ('error','local','missing') for r in results)
    if stage=='pre':
        return not any(r.get('api')=='auction_morning_grab_amount' and r.get('status')=='ready' for r in results)
    if stage=='paper':
        return any(r.get('freeze',{}).get('state') in ('auction_evidence_incomplete','closing_evidence_incomplete') for r in results)
    return False

async def tick(now=None):
    now=now or datetime.now(SH); day=now.date().isoformat()
    # Account monitoring has its own durable lock and must not queue behind bulk backfills.
    from app.services.paper_account import trigger
    from app.services import market_feed, auction_poll
    market_feed.trigger(now)
    auction_poll.trigger(now)
    trigger(now)
    due=slots(now)
    if not due:return {'state':'outside_schedule'}
    # A dedicated session lock prevents overlapping timer/manual ticks.
    async with engine.connect() as guard:
        if not (await guard.execute(text('SELECT pg_try_advisory_lock(889920026)'))).scalar():return {'state':'busy'}
        try:
            ev=await wb.evidence(day)
            calendar=ev.get('basic_trade_calendar',{})
            if calendar.get('status')!='ready':
                result=await wb.liangmai.call('basic_trade_calendar',{'year':day[:4]},ttl=3600)
                await wb.save_evidence('basic_trade_calendar',day,result)
                calendar=(await wb.evidence(day)).get('basic_trade_calendar',{})
            if calendar.get('status')!='ready':return {'state':'calendar_unavailable'}
            if day not in {source_date(r) for r in (calendar.get('payload') or [])}:return {'state':'closed'}
            for slot,stage in due:
                key=f'{day}:{slot}:{stage}'
                async with engine.connect() as c:
                    prior=(await c.execute(text('SELECT s.job_id,s.attempts,j.status,j.created_at,j.results FROM wb_schedule_runs s JOIN wb_jobs j ON j.id=s.job_id WHERE slot=:key'),{'key':key})).first()
                retry_delay=45 if stage in ('pre','paper') and '09:26'<=now.strftime('%H:%M')<'09:30' else 300
                if prior and (not retry_needed(stage,prior.status,prior.results) or prior.attempts>=3 or (now-prior.created_at).total_seconds()<retry_delay):continue
                codes=[]
                if stage in ('intraday','history','watchquote'):
                    screen=await wb.build(day)
                    codes=shortlist(screen['rows'])
                    # Frozen selections keep their charts even when the full-market feed fails.
                    async with engine.connect() as c:
                        selected=(await c.execute(text('SELECT DISTINCT code FROM wb_paper_signals WHERE trade_date=:day ORDER BY code'),{'day':day})).scalars().all()
                    if stage=='watchquote':
                        previous=max((source_date(r) for r in calendar.get('payload',[]) if source_date(r) and source_date(r)<day),default=None)
                        async with engine.connect() as c:
                            prior=(await c.execute(text("SELECT payload FROM wb_paper_batches WHERE trade_date=:day AND phase='review'"),{'day':previous})).scalar() if previous else None
                        observation=[r['code'] for r in (prior or {}).get('rows',[])]
                        codes=rotating_watch_codes(selected,observation+codes,now.hour*60+now.minute)
                    elif stage=='intraday':
                        async with engine.connect() as c:
                            account=(await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar() or {}
                        codes=intraday_codes(account,day,selected,codes,rotation=(now.hour*60+now.minute)//5)
                    else:codes=list(dict.fromkeys([*selected,*codes]))[:20]
                    if not codes:continue
                result=await wb.start_job(day,stage,codes)
                if not result['ok']:return {'state':'busy'}
                async with engine.begin() as c:
                    await c.execute(text('INSERT INTO wb_schedule_runs(slot,job_id,stage) VALUES(:slot,:job,:stage) ON CONFLICT(slot) DO UPDATE SET job_id=EXCLUDED.job_id,attempts=wb_schedule_runs.attempts+1'),{'slot':key,'job':result['job_id'],'stage':stage})
                return {'state':'started','stage':stage,'job_id':result['job_id']}
            return {'state':'already_run'}
        finally:
            await guard.execute(text('SELECT pg_advisory_unlock(889920026)'))

async def status():
    async with engine.connect() as c:
        rows=(await c.execute(text('''SELECT s.slot,s.stage,j.status,j.progress,j.total,j.results,j.created_at,j.finished_at
          FROM wb_schedule_runs s JOIN wb_jobs j ON j.id=s.job_id ORDER BY s.created_at DESC LIMIT 30'''))).mappings().all()
    runs=[]
    for row in rows:
        r=dict(row)
        if r['status']=='done' and any(x.get('status') not in ('ready','local') for x in r['results']):r['status']='partial'
        r.pop('results',None);runs.append(r)
    return {'owner':'systemd','schedule':[{'time':t,'stage':s,'name':n} for t,s,n in SCHEDULE],
            'intraday':'交易日每分钟入选股及轮巡观察池报价，每5分钟尝试全市场/情绪/涨跌停/重点分时；09:35–10:00优先冻结实时模拟确认，独立于盘后重建',
            'runs':runs,'note':'休市不采集；缺失明确展示。错过的竞价不以当前行情补造。'}
