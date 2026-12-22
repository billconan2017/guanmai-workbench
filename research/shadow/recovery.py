"""Prospective paper-only trial. PostgreSQL is SELECT-only; a separate SQLite holds all books."""
import asyncio, copy, fcntl, json, os, sqlite3, sys, hashlib
from pathlib import Path
from datetime import datetime
from sqlalchemy import event, text
from app.database import engine
from app.services import (paper_account as pa, market_session as sessions, dynamic_entry as dyn,
    minute_bars as bars, entry_preflight as check, disclosure_guard, exit_limits, live_inputs)
from app.services.data_evidence import quote_time, SH
from app.shadow.ledger import valid_breadth
from app.shadow.signals import _breadth
from app.liangmai.client import liangmai
from app.liangmai.parsing import snapshot_records

ROOT=Path.home()/'.local/share/guanmai/research/recovery-v1'
def now(): return datetime.now(SH)
def pack(x): return json.dumps(x,ensure_ascii=False,allow_nan=False,separators=(',',':'),default=str)
def holding(state): return [p for p in state['positions'] if not p.get('closed_at')]
def value(state): return round(state['cash']+sum(p['mark']*p['shares'] for p in holding(state)),2)

@event.listens_for(engine.sync_engine,'do_connect')
def readonly(dialect,record,args,kw):
    kw.setdefault('server_settings',{}).update(default_transaction_read_only='on',
        statement_timeout='7500',lock_timeout='500',application_name='guanmai-shadow-readonly')
@event.listens_for(engine.sync_engine,'before_cursor_execute')
def select_only(conn,cursor,query,params,ctx,many):
    if query.lstrip().split(None,1)[0].upper() not in ('SELECT','SHOW','WITH'):
        raise RuntimeError('blocked non-read statement')

async def current():
    async with engine.connect() as c:
        if await c.scalar(text('SHOW transaction_read_only'))!='on': raise RuntimeError('writer')
        return await c.scalar(text('SELECT state FROM wb_sim_account WHERE id=1'))

def seed(main,at,criterion="first"):
    rules=main['rules']
    if (holding(main) or rules['initial_cash']!=10000 or rules['max_positions']!=1
        or rules.get('allocation')!='single-cash-v1' or rules['version']!=dyn.VERSION
        or rules['daily_loss_pause']!=.03 or rules['drawdown_pause']!=.1
        or not pa.drawdown_breached(main['cash'],main['peak_equity'],rules['drawdown_pause'])):
        raise ValueError('requires a flat paused single-position baseline')
    day=at.date().isoformat()
    def start(cap,ignore):
        s=pa.initial(at)
        s.update(cash=cap,peak_equity=cap,rules=copy.deepcopy(rules),open_day=day,
                 opening_equity=main['opening_equity'] if cap==main['cash'] else cap)
        if ignore: s['rules']['drawdown_pause']=1.
        return s
    c=main['cash']
    return dict(started_at=at.isoformat(),rules=rules,principal=c,high=main['peak_equity'],
        criterion=criterion,observer_base=c,phase='watch',since=day,won=None,events=[],breadth={},books={
        'shadow_10000':start(10000,True),'no_peak':start(c,True),
        'recovery':start(c,False),'observer':start(c,True)},report={})

def qualified(b,day):
    return bool(isinstance(b,dict) and all(b.get(k) for k in ('batch','asof','first','last','observed','received_at'))
                and valid_breadth(b,day))

def same_day_receipt(day,t):
    try:
        f=ROOT.parent/'shadow-v1'/'screenings'/(day+'.json')
        b=json.loads(f.read_bytes())['feed']['breadth']['09:40']
        if qualified(b,day) and quote_time(b['received_at'])<=t:
            return dict(b, origin='contemporaneous_screening',imported_at=t.isoformat())
    except (OSError,KeyError,TypeError,ValueError):pass
    return None

def unlock(s,day,cal,at):
    prev=max((d for d in cal if d<day),default=None)
    b=s['breadth'].get(prev)
    if s['criterion']=='two':
        prior=max((d for d in cal if prev and d<prev),default=None)
        older=s['breadth'].get(prior)
        if not qualified(older,prior) or 2*older['up']<=older['n']:return
    if (s['phase']=='watch' and s.get('won') and s['since']<s['won']<day and
        day in cal and qualified(b,prev) and b['up']*2>b['n'] and
        at.date().isoformat()==day and '09:30'<=at.strftime('%H:%M')<'11:30'):
        s['events'].append(dict(at=at.isoformat(),action='resume_shadow_only',evidence=b,win=s['won']))
        s.update(phase='resumed',protected=True,recover_peak=s['high'])
        s['books']['recovery']['peak_equity']=s['books']['recovery']['cash']

def active(s):
    k=['shadow_10000','no_peak'] if s['criterion']=='first' else []
    if s['phase']=='watch' and not s['won']: k.append('observer')
    if s['phase']=='resumed': k.append('recovery')
    return k

def after(s,name,book,at):
    day=at.date().isoformat()
    if name=='observer' and not s['won']:
        win=next((p for p in book['positions'] if p.get('closed_at') and p['pnl']>0
                  and p['buy_day']>s['since'] and p['closed_at'][:10]==day),None)
        if win and (s['criterion']=='first' or book['cash']>s['observer_base']):
            s['won']=day
            s['events'].append(dict(action='net_win',at=win['closed_at'],pnl=win['pnl'],net=round(book['cash']-s['observer_base'],2),code=win['code']))
    if name!='recovery': return
    if value(book)>=s['recover_peak'] and at.strftime('%H:%M')>='15:00' and all(
            str(p.get('mark_at'))[:10]==day and str(p['mark_at'])[11:16]>='15:00' for p in holding(book)):
        s['protected']=False
    s['high']=max(s['high'],value(book))
    if not holding(book) and pa.drawdown_breached(value(book),book['peak_equity'],book['rules']['drawdown_pause']):
        s.update(phase='manual_review' if s['protected'] else 'watch',since=day,won=None)
        s['events'].append(dict(action=s['phase'],at=at.isoformat(),equity=value(book)))
        if s['phase']=='watch':
            ob=pa.initial(at)
            ob.update(rules=dict(s['rules'],drawdown_pause=1.),cash=book['cash'],peak_equity=book['cash'])
            s['books']['observer']=ob
            s['observer_base']=ob['cash']

def run_books(s,at,cal,candidates,packets,gate,news,per_book=None):
    day=at.date().isoformat()
    unlock(s,day,cal,at)
    for name in active(s):
        account=s['books'][name]
        blocked=(day<=s['since'] or any(p.get('closed_at','')[:10]==day and
                 p.get('pnl',0)>0 for p in account['positions']))
        selected=[] if name=='observer' and blocked else candidates
        # The core transition is pure. No main-account run(), candidate registration or fill syncing.
        before=len(account['orders'])
        own={**packets,**(per_book or {}).get(id(account),{})}
        for item in selected:
            k=item['code']
            if k in own and own[k].get('quote') and not own[k].get('entry_validation'):
                own[k]=dict(own[k],entry_validation={'issue':'未核验，禁止买入','limits':[]})
        if name=='observer' and selected and holding(account):
            # Match the archive replay. A profitable full close freezes the observer
            # through this session, even when cumulative P&L is still negative.
            sold,_=pa.advance(account,at,cal,[],own,gate,disclosure=news)
            if any(p.get('closed_at')==at.isoformat() and p.get('pnl',0)>0 for p in sold['positions']):
                selected=[]
        book,daily=pa.advance(account,at,cal,selected,own,gate,disclosure=news)
        if not selected and account.get('open_day')==day:
            book['entry_decisions']=account.get('entry_decisions',{})
        for order in book['orders'][before:]:
            if order['side']=='buy':
                proof=own[order['code']].get('entry_validation')
                if not proof or proof['issue'] or not proof['limits']: raise ValueError('unverified')
                order['evidence']['entry_validation']=proof
                order['evidence']['news_checked']=news.get('asof')
        if book['cash']<0 or len(holding(book))>1: raise RuntimeError('cash invariant')
        s['books'][name]=book
        s['report'][name]=daily
        after(s,name,book,at)

async def read_ev(day):
    async with engine.connect() as c:
        rows=(await c.execute(text("""SELECT api,status,payload,fetched_at FROM wb_evidence
            WHERE trade_date=:d AND api IN ('market_snapshot_all','market_snapshot_youzi',
             'stockpool_limit_up','stockpool_broken_board','stockpool_strong','basic_stock_list')"""),{'d':day})).mappings()
        return {r['api']:dict(r) for r in rows}

async def roster(day):
    async with engine.connect() as c:
        candidates=[dict(s) for s in (await c.execute(text("""SELECT id,code,name,strategy,trade_date,created_at,evidence
            FROM wb_paper_signals WHERE trade_date=:d AND strategy=:s ORDER BY (evidence->>'rank')::int,id"""),
            {'d':day,'s':dyn.STRATEGY})).mappings()]
    return candidates

async def inputs(day,cal):
    candidates=await roster(day)
    codes=list(dict.fromkeys(s['code'] for s in candidates))
    if not codes:return [],{}
    t=now()
    one,snap=await bars.minute_sets(codes,day,t)
    many=await bars.execution_bars5_many(codes,day,t,snapshot=snap)
    packets={k:dict(minutes=many.get(k,[]),minutes1=one.get(k,[]),
                 minutes_observed_at=t.isoformat(),minute_source='snapshot') for k in codes}
    async with engine.connect() as c:
        await pa.attach_fallback_volumes(c,candidates,packets,day,t,cal)
    return candidates,packets

async def band(k,q,day,ctx):
    # Reconcile the same local and gateway exit proofs, with no wb.save_evidence.
    local=[]
    try:
        local=await asyncio.wait_for(exit_limits.lookup(k,day,now(),q,ctx),1.8)
    except exit_limits.LimitConflict:return [],'local_conflict'
    except Exception:pass
    try:
        remote=await asyncio.wait_for(live_inputs._remote_limits(k,day,now(),q,True),4.0)
    except exit_limits.LimitConflict:return [],'remote_conflict'
    except Exception:remote=[]
    if local and remote and any((pa.number(r.get('l')),pa.number(r.get('h')))!=(local[0]['l'],local[0]['h']) for r in remote):
        return [],'conflict'
    return remote or local,('remote' if remote else 'local' if local else 'missing')

def eligible_quotes(cs,packets,t):
    codes=[]
    for item in cs:
        k=item['code']; p=packets[k]
        signal=dyn.signal(p['minutes'],t,item['evidence'].get('opening_eligible',False),
                          minutes1=p['minutes1'],fallback_days=p.get('fallback_days'))
        if signal['state']=='confirmed' and k not in codes: codes.append(k)
    return codes

async def step(s,day,cal,t):
    studies=[s['first'],s['net'],s['two']]
    for z in studies: unlock(z,day,cal,t)
    books=[z['books'][b] for z in studies for b in active(z)]
    held={}
    for book in books:
        for pos in holding(book): held.setdefault(pos['code'],[]).append((pos,book['orders']))
    cs,packets=[],{}
    problems=[]
    if '09:30'<=t.strftime('%H:%M')<'11:30':
        try:cs,packets=await asyncio.wait_for(inputs(day,cal),10)
        except Exception as e:problems.append('inputs:'+type(e).__name__)
    elif t.strftime('%H:%M')>='11:30' and s['first']['started_at'][:10]!=day:
        cs=await roster(day)
    for k in held: packets.setdefault(k,{})
    codes=list(dict.fromkeys(list(held)+(eligible_quotes(cs,packets,now()) if t.hour<12 and t.strftime("%H:%M")<"11:30" else [])))
    if codes:
        await liangmai.connect()
        for i in range(0,len(codes),50):
            group=codes[i:i+50]
            try:
                r=await asyncio.wait_for(liangmai.call('market_quote_multi',{'stock_codes':','.join(group)},ttl=0,timeout=5),7)
                obs=now()
                views=snapshot_records(r.get('data')) if r.get('ok') else []
                for k in group:
                    quotes=[q for q in views if q.get('code')==k]
                    if len(quotes)!=1:
                        problems.append('missing_or_ambiguous:'+k)
                        if quotes:packets[k]['ambiguous']=True
                        continue
                    q=quotes[0]
                    if quote_time(q.get('t')) and quote_time(q['t'])<=obs:
                        packets[k].update(quote=q,quote_received_at=obs.isoformat())
                    else:problems.append('invalid_timestamp:'+k)
            except Exception as e:problems.append('quote:'+type(e).__name__)
    ev=await read_ev(day) if held or packets else {}
    # Each lane gets only its own position's price-limit evidence. Do not use
    # another lane's mark as a buy quote, or reuse an exit band for entry.
    per_book={}
    for book in books:
        for pos in holding(book):
            k=pos['code']
            one={k:dict(packets[k])}
            pa.fill_held_quotes(one,{k:pos},ev,now(),{k} if one[k].get('ambiguous') else set())
            p=one[k];q=p.get('quote',{})
            if pa.market_open(now()) and pa.sellable_shares(pos,day) and pa.fresh(q,now()):
                proof=ev if q.get('quote_source')!='market_snapshot_all' else dict(ev,market_snapshot_all={})
                ctx=(proof,pos,book['orders'],cal)
                cachekey=pack([pos.get('bought_at'),q,k])
                if cachekey not in per_book:per_book[cachekey]=await band(k,q,day,ctx)
                p['limits'],p['exit_reason']=per_book[cachekey]
                if not p['limits']:problems.append('exit_'+p['exit_reason']+':'+k)
            per_book[id(book)]=one
    if held:ev=await read_ev(day)
    market=pa.market_gate(ev,now())
    at=now()
    if str(at.date())!=day or (at-t).total_seconds()>48:raise ValueError('elapsed')
    entry_rows=cs if at.strftime('%H:%M')<'11:30' else []
    for x in entry_rows:
        packets[x['code']]['sector']=dyn.sector_gate(ev,(x['evidence'].get('row') or {}).get('industry'),at)
    news=disclosure_guard.screening(day,at)
    check.recheck(packets,entry_rows,day,at,news,ev)
    for x in entry_rows:
        p=packets[x['code']]
        if p.get('quote') and not p.get('entry_validation'):
            p['entry_validation']=dict(issue='未核验，禁止买入',limits=[])
    # Only real-time checks produce fills, regardless of timer activation lag.
    for z in studies:
        run_books(z,at,cal,cs,packets,market,news,per_book)
    s.update(asof=at.isoformat(),candidate_count=len(cs),requested=codes,issues=problems,
        quote_receipts={k:{key:packets[k].get(key) for key in ('quote','quote_received_at','entry_validation')} for k in codes})
    return at

def save(db,key,s):
    a,b,c=s['first'],s['net'],s['two']
    summaries={}
    for k,z,name in [('shadow_10000',a,'shadow_10000'),('no_peak',a,'no_peak'),
              ('first_win_recovery',a,'recovery'),('cumulative_recovery',b,'recovery'),
              ('observer_first',a,'observer'),('observer_net',b,'observer'),('two_days',c,'recovery'),('observer_two',c,'observer')]:
        book=z['books'][name]
        daily=z['report'].get(name,{})
        summaries[k]=dict(equity=value(book),cash=book['cash'],holdings=[p['code'] for p in holding(book)],
           fills=len(book['orders']),daily_pnl=daily.get('daily_pnl'),last_tick=book['last_tick'],
           stale_codes=daily.get('stale_codes',[]),confirmed=daily.get('confirmed'))
    out=dict(at=now().isoformat(),started=a['started_at'],session=s['session'],production=s['production'],
        phases={z['criterion']:dict(phase=z['phase'],won=z['won'],events=z['events']) for z in (a,b,c)},
        books=summaries,pg_readonly=True,asof=s.get('asof'),candidates=s.get('candidate_count'),
        requests=s.get('requested',[]),issues=s.get('issues',[]),breadth=a['breadth'].get(key[:10]))
    from overview import publish
    report=publish(ROOT,s,out,key)
    audit=dict(status=out,quotes=s.get('quote_receipts',{}),records={z['criterion']:z['report'] for z in (a,b,c)})
    with db:
        db.execute("INSERT INTO ticks VALUES (?,?)",(key,pack(audit)))
        db.execute("INSERT OR REPLACE INTO ledger VALUES (1,?)",(pack(s),))
    tmp=ROOT/'status.tmp'
    tmp.write_text(json.dumps(out,ensure_ascii=False,indent=2))
    tmp.replace(ROOT/'status.json')
    for name in ('影子账户.md',key[:10]+'.md'):
        tmp.write_text(report)
        tmp.replace(ROOT/name)
    print(key,'pg=read-only',s['session']['state'],'first='+a['phase'],'net='+b['phase'],
          'positions='+str(sum(len(row['holdings']) for row in summaries.values())),'exceptions='+str(len(out['issues'])))

async def tick(db):
    at=now(); day=str(at.date()); hm=at.strftime('%H:%M')
    key=day+' '+hm
    if hm=='09:40': key+=' check'+str(at.second//10)
    if db.execute('SELECT 1 FROM ticks WHERE k=?',(key,)).fetchone():return
    cal=sorted(set(await sessions.stored_calendar()))
    session=sessions.session_state(day,cal)
    main=await current()
    row=db.execute('SELECT v FROM ledger WHERE k=1').fetchone()
    if row: s=json.loads(row[0])
    else:s=dict(first=seed(main,at),net=seed(main,at,'net'),two=seed(main,at,'two'))
    if not check.enabled() or s['first']['rules']!=main['rules'] or bars.configured_source()!='snapshot':
        raise RuntimeError('unexpected rule or preflight version')
    s.update(session=session,production=dict(at=main.get('last_tick'),cash=main['cash'],equity=value(main),
             holdings=len(holding(main)),peak=main['peak_equity']),issues=[],requested=[],quote_receipts={})
    if session['is_trade_day']:
        if hm>='09:40' and not qualified(s['first']['breadth'].get(day),day):
            receipt=same_day_receipt(day,at)
            if receipt:
                for k in ('first','net','two'):s[k]['breadth'][day]=receipt
        if hm=='09:40' and not qualified(s['first']['breadth'].get(day),day):
            cut=at.replace(second=0,microsecond=0)
            z=dict(day=day,breadth={})
            await _breadth(z,cut,now(),observation_only=True)
            for k in ('first','net','two'):s[k]['breadth'][day]=z['breadth'].get(hm,{})
        if (pa.market_open(at) or hm in ('11:30','15:00','15:01','15:05')) and s.get('asof','')[:16]!=at.isoformat()[:16]:
            await step(s,day,cal,at)
    save(db,key,s)

async def go():
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (ROOT/'writer.lock').open('a') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db=sqlite3.connect(ROOT/'trial.sqlite3',timeout=2)
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('CREATE TABLE IF NOT EXISTS ledger(k INTEGER PRIMARY KEY,v TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS ticks(k TEXT PRIMARY KEY,v TEXT)')
            await asyncio.wait_for(tick(db),49)
        finally:
            db.close()
            await liangmai.close()
            await engine.dispose()

if __name__=='__main__':
    try: asyncio.run(go())
    except Exception as exc:
        import traceback
        print('trial failed',type(exc).__name__,[(Path(f.filename).name,f.lineno) for f in traceback.extract_tb(exc.__traceback__)],file=sys.stderr)
        sys.exit(1)
