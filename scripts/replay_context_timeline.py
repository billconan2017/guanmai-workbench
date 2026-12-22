"""Read-only virtual-clock replay of context_limit_v1 using original collected snapshots."""
import argparse,asyncio,json,sys,hashlib
from pathlib import Path
from datetime import datetime
from collections import Counter
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from sqlalchemy import text
from fastapi.encoders import jsonable_encoder
from app.database import engine
from app.services.context_strategy import build,auction_candidates,live_check,KEYS,VERSION
from app.services.research import preparation_rows
from app.services.execution_desk import contextual_decision
from app.services.recent_replay import evaluate,POLICY
from app.services.data_evidence import SH,quote_time
from app.liangmai.parsing import records,source_date


def at(day,hm):return datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SH)

def visible_bars(payload,clock):
    return [r for r in records(payload) if (t:=quote_time(r.get('t'))) is not None and t<=clock]

async def snapshot(day,clock,keys):
    async with engine.connect() as c:
        rows=(await c.execute(text("""SELECT DISTINCT ON(api) id,api,status,payload,fetched_at FROM wb_evidence_history
          WHERE trade_date=:day AND api=ANY(:keys) AND fetched_at<=:clock
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date=CAST(:day AS date)
          ORDER BY api,fetched_at DESC,id DESC"""),{'day':day,'keys':list(keys),'clock':clock})).mappings().all()
    return {r['api']:dict(r) for r in rows}

async def main(args):
    async with engine.connect() as c:
        calrows=(await c.execute(text("SELECT payload FROM wb_evidence WHERE api IN ('basic_trade_calendar','calendar_previous_year','calendar_next_year')"))).scalars().all()
        coverage=(await c.execute(text("SELECT min(trade_date),max(trade_date),count(*) FROM wb_evidence_history WHERE api='market_snapshot_all'"))).first()
    # A failed calendar fetch is archived as a JSON null; skip it instead of
    # crashing, and fail closed if the remaining payloads cannot cover the range.
    calendar=sorted({d for payload in calrows if payload for x in payload if (d:=source_date(x))})
    if not calendar or min(calendar)>args.start or max(calendar)<args.end:
        raise SystemExit(f'交易日历覆盖不足：请求 {args.start}..{args.end}，日历 {calendar[0] if calendar else None}..{calendar[-1] if calendar else None}，拒绝回放')
    days=[d for d in calendar if args.start<=d<=args.end]
    report={'version':VERSION,'kind':'historical_virtual_clock','start':args.start,'end':args.end,'generated_at':datetime.now(SH).isoformat(),
      'coverage':{'snapshot_start':coverage[0],'snapshot_end':coverage[1],'market_snapshots':coverage[2]},'days':[],'trades':[],
      'policy':{'close_clock':'22:05:00','auction_clock':'09:29:59','morning_clock':'09:35:59—09:59:59逐分钟；10:00:00截止','version':VERSION},
      'note':'新规则应用于旧快照的虚拟时钟回放，不是历史真实推荐/实盘。仅取当时已采集数据，盘后补采不能授权早盘买入；分钟线只显示已完成时点。日历是当前已知交易日集合，未还原当年日历发布版本。每笔独立1万元、费用与原模拟一致，不是组合收益。'}
    close_keys=KEYS+('stockpool_strong','lhb_daily','stockpool_limit_down')
    for day in days:
        ix=calendar.index(day)
        if ix<2:continue
        prev,older=calendar[ix-1],calendar[ix-2]
        ev=await snapshot(prev,at(prev,'22:05:00'),close_keys)
        old=await snapshot(older,at(older,'22:05:00'),close_keys)
        context=build(preparation_rows(ev),ev,old,prev,older,at(prev,'22:05:00'))
        auction=await snapshot(day,at(day,'09:29:59'),('auction_morning_grab_amount',))
        item=auction.get('auction_morning_grab_amount',{});stamp=quote_time(item.get('fetched_at'))
        auction_ok=item.get('status')=='ready' and stamp is not None and stamp>=at(day,'09:26:00')
        candidates=auction_candidates(context,records(item.get('payload')),day) if context['ready'] and auction_ok else []
        audit={'day':day,'signal_day':prev,'regime':context['regime'],'close_ready':context['ready'],'gaps':context['gaps'],
          'observations':len(context['rows']),'auction_available':auction_ok,'auction_candidates':len(candidates),
          'close_snapshot_ids':{k:v['id'] for k,v in ev.items()},'prior_snapshot_ids':{k:v['id'] for k,v in old.items()},
          'auction_snapshot_id':item.get('id'),'codes':[r['code'] for r in candidates],
          'observation_codes':[r['code'] for r in context['rows']]}
        report['days'].append(audit)
        states={r['code']:{'candidate':r,'events':[],'gate':None,'entry':None,'diagnostics':[]} for r in candidates}
        for hm in [f'09:{m:02d}:59' for m in range(35,60)]+['10:00:00']:
            clock=at(day,hm)
            active=[s for s in states.values() if s['entry'] is None and (s['gate'] is None or s['gate']['state']=='confirmed')]
            if not active:break
            market=await snapshot(day,clock,KEYS)
            for s in active:
                row=s['candidate'];code=row['code']
                minute_key='paper_live_minute:'+code;limit_key='paper_live_limits:'+code
                packet=await snapshot(day,clock,(minute_key,limit_key))
                minute=visible_bars(packet.get(minute_key,{}).get('payload'),clock)
                limits=records(packet.get(limit_key,{}).get('payload'))
                decision,ctx=contextual_decision(day,clock,minute,s['gate'],calendar,limits,row,{**POLICY,'version':VERSION},market)
                if decision:
                    kind,value=decision;s[kind]=value
                    s['events'].append({'time':hm,'kind':kind,'value':value,'market_context':ctx,
                      'snapshot_ids':{k:v['id'] for k,v in {**market,**packet}.items()}})
                    if kind=='entry' and value['state']=='simulated':s['entry_minute']=minute;s['entry_limits']=limits
                else:
                    reason=ctx['reason'] if ctx and ctx['state']=='unknown' else '缺少当时个股分钟线或涨跌停证据'
                    if not s['diagnostics'] or s['diagnostics'][-1]['reason']!=reason or s['diagnostics'][-1]['minute_rows']!=len(minute) or s['diagnostics'][-1]['limit_rows']!=len(limits):
                        s['diagnostics'].append({'time':hm,'reason':reason,'minute_rows':len(minute),'limit_rows':len(limits)})
        for code,s in states.items():
            result={'entry_status':'unknown','paths':[],'decision_asof':at(day,'10:00:00').isoformat(),
                    'decision_evidence':{'entry_time':None,'auction_fill':'未使用09:25竞价成交'}}
            if s['entry'] and s['entry']['state']=='simulated':
                # Post-entry outcomes may use later EOD bars; never use them for the decision.
                keys=('paper_daily:'+day+':'+code,'paper_limits:'+day+':'+code)
                async with engine.connect() as c:
                    outcomes=(await c.execute(text('SELECT api,payload FROM wb_evidence WHERE api=ANY(:keys) ORDER BY fetched_at'),{'keys':list(keys)})).mappings().all()
                data={r['api']:r['payload'] for r in outcomes}
                # The gate instant is the decision clock: a 09:40 fill may consume
                # 09:35 evidence but never evidence that arrived after 09:40.
                gate_clock=at(day,(s['events'][0]['time'] if s['events'] else '09:40:00'))
                result=evaluate(s['candidate'],calendar,s['entry_minute'],records(data.get(keys[0])),records(data.get(keys[1]))+s['entry_limits'],gate_clock.isoformat())
                result['decision_asof']=gate_clock.isoformat()
                result['decision_evidence']={'entry_time':'09:40','fills_after':'09:35确认K线已完成','auction_fill':'未使用09:25竞价成交'} 
            report['trades'].append({'day':day,'code':code,'name':s['candidate']['name'],'state':(s['entry'] or s['gate'] or {}).get('state','unknown'),
              'events':s['events'],'diagnostics':s['diagnostics'],'result':result})
        print(day,context['regime'],'observe',len(context['rows']),'auction',len(candidates),flush=True)
    report['counts']=dict(Counter(t['state'] for t in report['trades']))
    report['summary']=[]
    for hold in (1,2,3):
        paths=[p for t in report['trades'] for p in t['result']['paths'] if p['hold']==hold]
        done=[p for p in paths if p['status']=='evaluated']
        report['summary'].append({'hold':hold,'count':len(done),'win_rate':round(sum(p['pnl']>0 for p in done)/len(done)*100,2) if done else None,
          'mean_net_pct':round(sum(p['net_pct'] for p in done)/len(done),3) if done else None,'statuses':dict(Counter(p['status'] for p in paths))})
    report['complete']=True
    report['source_hashes']={p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in ['scripts/replay_context_timeline.py','backend/app/services/context_strategy.py','backend/app/services/recent_replay.py','backend/app/services/execution_desk.py']}
    out=ROOT/'data/research/context_timeline_replay.json';out.parent.mkdir(parents=True,exist_ok=True)
    encoded=json.dumps(jsonable_encoder(report),ensure_ascii=False,indent=2)
    archive=out.parent/'context_replay_runs';archive.mkdir(exist_ok=True)
    (archive/(datetime.now(SH).strftime('%Y%m%dT%H%M%S')+'-'+VERSION+'.json')).write_text(encoded)
    tmp=out.with_suffix('.tmp');tmp.write_text(encoded);tmp.replace(out)
    print(json.dumps({'days':len(days),'counts':report['counts'],'summary':report['summary']},ensure_ascii=False))
    await engine.dispose()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--start',default='2026-09-18');parser.add_argument('--end',default='2026-10-09');args=parser.parse_args()
    if args.start>args.end:parser.error('start must precede end')
    asyncio.run(main(args))
