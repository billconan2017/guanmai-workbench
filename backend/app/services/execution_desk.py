"""Time-bounded paper confirmations. Never sends brokerage orders."""
import json
import asyncio
from datetime import datetime
from sqlalchemy import text
from fastapi.encoders import jsonable_encoder
from app.database import engine
from app.services.data_evidence import SH
from app.services import workbench as wb
from app.services import disclosure_guard
from app.services.recent_replay import confirmation_gate,evaluate,POLICY
from app.liangmai.parsing import records

from app.services.selection_funnel import STRATEGY, VERSION, LIMITS, auction_diagnostics
PRIMARY=STRATEGY

def phase_at(day,now):
 if day!=now.date().isoformat():return 'history'
 if now.weekday()>=5:return 'closed'
 hm=now.strftime('%H:%M')
 if hm<'09:26':return 'prepare'
 if hm<'09:30':return 'auction'
 if hm<'09:35':return 'wait_bar'
 if hm<'09:40':return 'confirm'
 if hm<'09:45':return 'wait_entry'
 if hm<'10:00':return 'tracking'
 if hm<'15:00':return 'manage'
 return 'review'

def event_decision(day,now,minute,gate=None,calendar=None,limits=None,candidate=None,policy=None):
 """Live events can only be frozen in their actual observation windows."""
 if day!=now.date().isoformat():return None
 hm=now.strftime('%H:%M')
 if gate is None:
  if '09:35'<=hm<'09:40':
   decision=confirmation_gate(day,minute)
   return ('gate',decision) if decision['state']!='unknown' else None
  if hm>='09:40':return ('gate',{'state':'missed','reason':'未在09:40前取得有效确认，禁止盘后补造实时入选'})
  return None
 if gate.get('state')!='confirmed' or hm<'09:45':return None
 if hm>='10:00':return ('entry',{'state':'missed','reason':'未在10点前核验模拟入场'})
 result=evaluate(candidate,calendar or [],minute,[],limits or [],day,policy=policy or POLICY)
 if result['entry_status']=='unknown':return None
 return ('entry',{'state':result['entry_status'],'reason':result['reason'],'result':result})

def contextual_decision(day,now,minute,gate,calendar,limits,candidate,policy,ev):
 """One decision path shared by the live runner and historical virtual clock."""
 from app.services.context_strategy import live_check
 decision=event_decision(day,now,minute,gate,calendar,limits,candidate,policy)
 # Deadlines are terminal even while market evidence is unavailable.
 if decision and decision[1].get('state')=='missed':return decision,None
 context=live_check(ev,day,now,candidate.get('context',{}).get('industry'))
 if context['state']=='rejected':return ('entry' if gate else 'gate',context),context
 if context['state']=='unknown':return None,context
 if decision:decision[1]['market_context']=context
 return decision,context

async def run(day,now=None):
 now=now or datetime.now(SH)
 if day!=now.date().isoformat() or not '09:35'<=now.strftime('%H:%M')<='10:00':
  return {'api':'paper_live','status':'ready','rows':0,'state':'outside_window'}
 async with engine.connect() as c:
  signals=[dict(r) for r in (await c.execute(text('SELECT * FROM wb_paper_signals WHERE trade_date=:d ORDER BY id'),{'d':day})).mappings()]
  saved=[dict(r) for r in (await c.execute(text('SELECT e.* FROM wb_paper_events e JOIN wb_paper_signals s ON s.id=e.signal_id WHERE s.trade_date=:d'),{'d':day})).mappings()]
 existing={(r['signal_id'],r['kind']):r for r in saved};packets={};written=0
 ev=await wb.evidence(day);calendar=ev.get('basic_trade_calendar',{}).get('payload') or []
 from app.services.market_session import session_state
 if not session_state(day,calendar)['is_trade_day']:return {'api':'paper_live','status':'ready','rows':0,'state':'closed_or_calendar_unknown'}
 semaphore=asyncio.Semaphore(2);locks={s['code']:asyncio.Lock() for s in signals}
 async def observe(s):
  nonlocal written
  async with semaphore,locks[s['code']]:
    if s['strategy']=='morning_dynamic_v2':return
    if s['created_at'].astimezone(SH).date().isoformat()!=day or s['created_at'].astimezone(SH).strftime('%H:%M')>='09:30':return
    gate=existing.get((s['id'],'gate'))
    if (s['id'],'entry') in existing or gate and gate['payload'].get('state')!='confirmed':return
    # A tampered/late gate cannot authorize an earlier simulated entry.
    if gate and gate['created_at'].astimezone(SH).strftime('%H:%M')>='09:40':return
    code=s['code']
    if code not in packets:
     from app.services import live_inputs
     minute=await live_inputs.minutes(code,day,now)
     limits=await live_inputs.limits(code,day,now) if now.strftime('%H:%M')>='09:45' else []
     packets[code]=(minute,limits)
    minute,limits=packets[code]
    observed=max(now,datetime.now(SH))
    if observed.strftime('%H:%M')<'09:40':
     from app.services.entry_quality import features,accepts,FILTERS
     quality=features(day,minute,s['evidence']['row'].get('auction_pct'))
     if quality['gate']!='unknown':
      quality.update(version='entry-quality-v1',observed_at=observed.isoformat(),research_only=True,filters={k:accepts(quality,k) for k in FILTERS})
      async with engine.begin() as c:
       await c.execute(text('INSERT INTO wb_paper_events(signal_id,kind,payload,created_at) VALUES(:id,:kind,CAST(:p AS JSONB),:now) ON CONFLICT DO NOTHING'),{'id':s['id'],'kind':'research:entry-quality-v1','p':json.dumps(quality,ensure_ascii=False),'now':observed})
    decision=event_decision(day,observed,minute,gate['payload'] if gate else None,calendar,limits,s['evidence']['row'],s['evidence'].get('policy',POLICY))
    from app.services import context_strategy as contextual
    if s['strategy']==contextual.STRATEGY and observed.strftime('%H:%M')<'10:00':
     decision,context=contextual_decision(day,observed,minute,gate['payload'] if gate else None,calendar,limits,s['evidence']['row'],s['evidence'].get('policy',POLICY),ev)
     if context and context['state']=='unknown':
      async with engine.begin() as c:
       await c.execute(text('INSERT INTO wb_paper_events(signal_id,kind,payload,created_at) VALUES(:id,:kind,CAST(:p AS JSONB),:now) ON CONFLICT DO NOTHING'),{'id':s['id'],'kind':'diagnostic:'+observed.strftime('%H%M'),'p':json.dumps(context,ensure_ascii=False),'now':observed})
    # A delayed 09:45 paper observation is not allowed to bypass a fresh veto.
    if gate and '09:45'<=observed.strftime('%H:%M')<'10:00':
     risk=disclosure_guard.block_for(disclosure_guard.screening(day,observed),code,s.get('name'))
     if risk:
      decision=('entry',dict(state='rejected',reason='公告风险：'+risk['reason'],disclosure=risk))
    if decision is None and '09:35'<=observed.strftime('%H:%M')<'10:00':
     diagnostic=confirmation_gate(day,minute) if not gate else evaluate(s['evidence']['row'],calendar,minute,[],limits,day,policy=s['evidence'].get('policy',POLICY))
     if diagnostic.get('state')=='unknown' or diagnostic.get('entry_status')=='unknown':
      # Append immutable per-minute diagnostics without creating an entry or changing its window.
      payload={'state':'unknown','reason':diagnostic.get('reason'),'observed_at':observed.isoformat(),'minute_rows':len(minute),'limit_rows':len(limits)}
      async with engine.begin() as c:
       await c.execute(text('INSERT INTO wb_paper_events(signal_id,kind,payload,created_at) VALUES(:id,:kind,CAST(:p AS JSONB),:now) ON CONFLICT DO NOTHING'),{'id':s['id'],'kind':'diagnostic:'+observed.strftime('%H%M'),'p':json.dumps(payload,ensure_ascii=False),'now':observed})
    if decision:
     kind,payload=decision;payload.update(observed_at=observed.isoformat(),policy_version=s['evidence'].get('policy',POLICY)['version'],minute_evidence=minute,limits_evidence=limits)
     async with engine.begin() as c:
      made=(await c.execute(text('INSERT INTO wb_paper_events(signal_id,kind,payload,created_at) VALUES(:id,:kind,CAST(:p AS JSONB),:now) ON CONFLICT DO NOTHING RETURNING id'),{'id':s['id'],'kind':kind,'p':json.dumps(jsonable_encoder(payload),ensure_ascii=False),'now':observed})).scalar()
      written+=bool(made)
 await asyncio.gather(*(observe(s) for s in signals))
 return {'api':'paper_live','status':'ready','rows':written,'state':'observed','signals':len(signals)}

async def load_window_audit(connection, day, signal_ids, limit=240):
 """Bounded read of the target day's in-window audit rounds (09:35<=asof<11:30).

 Only the per-signal decision slices are kept, newest round first, so neither
 the full audit table nor other days are ever loaded. Read-only.
 """
 if not signal_ids:
  return []
 keys=[str(i) for i in signal_ids]
 rows=(await connection.execute(text("""
  WITH rounds AS (
   SELECT id,payload FROM wb_sim_audit
   WHERE day=:day AND substring(payload->>'asof',1,10)=:day
     AND substring(payload->>'asof',12,5)>='09:35'
     AND substring(payload->>'asof',12,5)<'11:30'
   ORDER BY id DESC LIMIT :limit
  )
  SELECT DISTINCT ON (d.signal_id) a.asof, jsonb_build_array(to_jsonb(d)) AS decisions
    FROM rounds r
    CROSS JOIN LATERAL jsonb_to_record(r.payload) a(asof text, decisions jsonb)
    CROSS JOIN LATERAL jsonb_to_recordset(a.decisions)
      d(signal_id text, state text, reason text, signal_issue text, window_closed boolean, terminal_at text)
    WHERE d.signal_id = ANY(CAST(:keys AS text[]))
    ORDER BY d.signal_id, a.asof DESC, r.id DESC"""),{'day':day,'keys':keys,'limit':limit})).mappings().all()
 return [dict(r) for r in rows]

async def report(day):
 from app.services.market_session import status as session_status,stored_calendar
 session=await session_status(day)
 calendar=await stored_calendar()
 async with engine.connect() as c:
  signals=[dict(r) for r in (await c.execute(text('SELECT * FROM wb_paper_signals WHERE trade_date=:d ORDER BY strategy,id'),{'d':day})).mappings()]
  events=[dict(r) for r in (await c.execute(text('SELECT e.* FROM wb_paper_events e JOIN wb_paper_signals s ON s.id=e.signal_id WHERE s.trade_date=:d'),{'d':day})).mappings()]
  close=(await c.execute(text("SELECT trade_date,payload,created_at FROM wb_paper_batches WHERE phase='review' AND trade_date<=:d ORDER BY trade_date DESC LIMIT 1"),{'d':day})).mappings().first()
 async with engine.connect() as c:
  pre=(await c.execute(text("SELECT payload FROM wb_paper_batches WHERE phase='pre' AND trade_date=:d"),{'d':day})).scalar()
  previous=pre.get('previous_date') if pre else max((d for d in calendar if d<day),default=None)
  source=(await c.execute(text("SELECT trade_date,payload FROM wb_paper_batches WHERE phase='review' AND trade_date=:d"),{'d':previous or ''})).mappings().first()
 primary=(pre or {}).get('primary') or ('close_auction_v1' if pre and source and source['payload'].get('rule')!=VERSION else PRIMARY)
 from app.services.dynamic_entry import STRATEGY as DYNAMIC
 if any(s['strategy']==DYNAMIC for s in signals):primary=DYNAMIC
 account_state={};account_day={}
 if primary==DYNAMIC:
  async with engine.connect() as c:
   account_state=(await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar() or {}
   from app.services.paper_periods import for_day
   account_state, _, _ = for_day(account_state, day)
   account_day=(await c.execute(text('SELECT payload FROM wb_sim_days WHERE day=:d'),{'d':day})).scalar() or {}
 mapping={(e['signal_id'],e['kind']):e for e in events}
 items=[]
 for s in signals:
  gate=mapping.get((s['id'],'gate'));entry=mapping.get((s['id'],'entry'))
  diagnostics=[e for e in events if e['signal_id']==s['id'] and e['kind'].startswith('diagnostic:')]
  diagnostic=max(diagnostics,key=lambda e:e['created_at'])['payload'] if diagnostics else None
  state=(entry or gate or {}).get('payload',{}).get('state','waiting')
  items.append({'id':s['id'],'code':s['code'],'name':s['name'],'strategy':s['strategy'],'origin':s['evidence'].get('origin'),'setup':s['evidence'].get('version'),'score':s['evidence']['row'].get('score'),'auction_pct':s['evidence']['row'].get('auction_pct'),'state':state,'diagnostic':diagnostic,'entry_quality':mapping.get((s['id'],'research:entry-quality-v1'),{}).get('payload'),'reason':(entry or gate or {}).get('payload',{}).get('reason','等待09:35首根5分钟K线确认'),'observed_at':(entry or gate or {}).get('created_at'),'entry':entry['payload'].get('result') if entry else None,'result':s['result'],'review_reason':(s.get('result') or {}).get('reason') if state=='missed' else None})
 if primary==DYNAMIC:
  by_id={str(d['signal_id']):d for d in account_day.get('decisions',[]) if d.get('signal_id') is not None}
  dynamic_ids=[item['id'] for item in items if item['strategy']==DYNAMIC]
  from app.services import decision_outcome
  now=datetime.now(SH)
  audit=[]
  if decision_outcome.window_closed_for(day,now):
   async with engine.connect() as c:
    audit=await load_window_audit(c,day,dynamic_ids)
  for item in items:
   if item['strategy']!=DYNAMIC:continue
   decision=by_id.get(str(item['id']),{})
   order=next((o for o in account_state.get('orders',[]) if o['side']=='buy' and str(o.get('signal_id'))==str(item['id']) and o['at'][:10]==day),None)
   item.update(state='bought' if order else decision.get('state','waiting'),reason='已按当时报价模拟买入' if order else decision.get('reason','等待本轮早盘核验'),observed_at=order['at'] if order else account_day.get('asof'),setup=account_state.get('gates',{}).get(str(item['id']),{}).get('setup_name'))
   # Read-only derived verdict; original state/reason fields above stay intact.
   item['decision_outcome']=decision_outcome.derive(day,item['id'],now=now,orders=account_state.get('orders',[]),gates=account_state.get('gates',{}),day_decision=decision,audit_decisions=audit,summary_at=account_day.get('asof'))
 evaluated=[p for r in items if r['strategy']==primary and r['state']=='simulated' and (r['result'] or {}).get('execution_origin')=='prospective_confirmed' for p in r['result'].get('paths',[]) if p['hold']==1 and p['status']=='evaluated']
 stats={'count':len(evaluated),'win_rate':round(sum(p['pnl']>0 for p in evaluated)/len(evaluated)*100,1) if evaluated else None,'mean_net_pct':round(sum(p['net_pct'] for p in evaluated)/len(evaluated),3) if evaluated else None}
 active=[r for r in items if r['strategy']==primary]
 decisions=(pre or {}).get('auction_decisions',[])
 # Reinterpret legacy generic reasons only from the archived pre-freeze evidence.
 # Neither frozen batches nor execution events are rewritten.
 if pre and source and (not decisions or any('status' not in r for r in decisions)):
  async with engine.connect() as c:
   archived=(await c.execute(text("SELECT payload FROM wb_evidence_history WHERE trade_date=:d AND api='auction_morning_grab_amount' AND fetched_at <= (SELECT created_at FROM wb_paper_batches WHERE trade_date=:d AND phase='pre') ORDER BY fetched_at DESC LIMIT 1"),{'d':day})).scalar()
  if archived is not None:
   from app.services.recent_replay import choose_candidates
   rows=source['payload'].get('rows',[]);hot={r['code'] for r in rows}
   eligible={r['code'] for r in choose_candidates(records(archived),day,hot,limit=len(hot))}
   decisions=auction_diagnostics(rows,records(archived),day,{r['code'] for r in active},eligible)
 if primary==DYNAMIC:
  decisions=[{'code':s['code'],'name':s['name'],'status':'watching','reason':'盘中新发现，等待后续形态' if s['evidence'].get('origin')=='intraday-strength-v1' else '前晚入池，早盘持续观察'} for s in signals if s['strategy']==DYNAMIC]
 funnel={'version':(pre or {}).get('rule'),'source_date':source['trade_date'] if source else None,'observation':len(source['payload'].get('rows',[])) if source else None,'auction':len(active),'confirmed':sum(mapping.get((r['id'],'gate'),{}).get('payload',{}).get('state')=='confirmed' for r in active),'qualified':sum(r['state']=='simulated' for r in active),'decisions':decisions,'missing':sum(r.get('status')=='missing' for r in decisions),'excluded':sum(r.get('status')=='excluded' for r in decisions),'limits':LIMITS}
 phase=phase_at(day,datetime.now(SH)) if session['is_trade_day'] else 'closed'
 if primary==DYNAMIC:
  funnel.update(version=account_state.get('rules',{}).get('version'),confirmed=account_day.get('confirmed',0),qualified=account_day.get('buys',0))
  if session['is_trade_day'] and day==datetime.now(SH).date().isoformat() and '09:35'<=datetime.now(SH).strftime('%H:%M')<'11:30':phase='tracking'
 return {'funnel':funnel,'stats':stats,'day':day,'phase':phase,'primary':primary,'policy':account_state.get('rules',{}) if primary==DYNAMIC else POLICY,'items':items,'last_close':dict(close) if close else None,'counts':{state:sum(r['state']==state for r in items if r['strategy']==primary) for state in ('waiting','confirmed','simulated','rejected','missed','not_entered','bought','risk','filtered','expired')},'note':'新版以模拟账户实时决策为准；旧版保留研究对照。未验证持续盈利。'}
