"""One session, one frozen roster and one native feed for three isolated studies.
Call collect with a mutable, durable dict every few seconds from a single writer.
Signal timestamps are actual decisions, never backdated to minute labels.
"""
import asyncio
from datetime import timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.liangmai.parsing import source_date
from app.services.data_evidence import SH, quote_time
from app.shadow import feed_pool, leadership, feed_sources as feed
from app.shadow.feed_rules import DUAL, LEADER, PULL, cut, advance

GATES = (10,15,20,25)
DAY_START = {DUAL:5,LEADER:5,PULL:20}


def _day(day):
    return dict(day=day, roster={},status='等待正式竞价',finished=None,events=[],signals=[],
                observations=[],breadth={},tracks={},minutes={},attempts={},remote_calls=0)


def _install(s, book, at):
    s.update(book, frozen_at=at.isoformat(), status='观察中' if book['roster'] else '正式竞价空池')
    for code,r in book['roster'].items():
        modes=[DUAL,PULL] if r['formal'] else []
        if leadership.verified(r.get('board'),code,s['day']):
            modes.append(LEADER)
        s['tracks'][code]={k:dict(want=DAY_START[k]) for k in modes}
        s['minutes'][code]={}


def _peers(s):
    return {c for k,tr in s['tracks'].items() if tr.get(LEADER,{}).get('want')==15
            for c in s['roster'][k]['board']['identity']['follower_codes']}


async def _breadth(s, t, at, observation_only=False):
    hm=t.strftime('%H:%M')
    if s['breadth'].get(hm,{}).get('ok') or not t<=at<=t+feed.SPAN:
        return
    try:
        r=await asyncio.wait_for(feed.breadth(t, at),2)
        if observation_only and not r.get('ok'):
            peers = _peers(s) if hm=='09:45' else set()
            r=await asyncio.wait_for(feed.observation_breadth(t, at, peers),2) or r
    except (SQLAlchemyError,OSError,TimeoutError):
        r=dict(ok=False,reason='市场截面暂不可读')
    checked=feed.clock()
    if checked>t+feed.SPAN:
        return
    changes=r.pop('peer_changes',None)
    if r.get('ok'):
        first,last,received=(quote_time(r[k]) for k in ('first','last','observed'))
        if not (t-timedelta(minutes=1)<first<=last<=t and last<=received<=at
                and 0<=r['up']<=r['n'] and r['n']>=4500):
            r=dict(ok=False,reason='截面来源、样本或时间异常')
        elif observation_only and hm=='09:45' and changes is not None:
            # A raw packet's peers must not be looked up in the merged minute table.
            s['changes']=changes
    s['breadth'][hm]=dict(r,day=s['day'],t=hm,received_at=checked.isoformat())


def _stop(s,k,at,reason,only=None):
    for name,track in s['tracks'][k].items():
        if 'want' in track and (only is None or name==only):
            i=track.pop('want')
            track.update(status='缺证',reason=reason)
            s['events'].append(dict(code=k,strategy=name,quote=cut(s['day'],i).isoformat(),
                                    state='缺证',reason=reason,at=at.isoformat()))


def _sequence(s,k,i):
    rows=s['minutes'][k]
    return all(str(n) in rows for n in range(i+1))


def _apply(s,k,i,at):
    d=s['day']
    t=cut(d,i)
    r=s['roster'][k]
    rows=[s['minutes'][k][str(n)] for n in range(i+1)]
    data=[p['row'] for p in rows]
    received=max(quote_time(p['received']) for p in rows)
    if not t<=received<=at<=t+feed.SPAN:
        raise ValueError('收件或判定迟到')
    opening=data[0]
    pc=rows[0]['pc']
    if pc!=feed.fen(r['base']):
        raise ValueError('昨收与盘前证据不一致')
    limits=feed.opening_limits(k,r['name'],d,dict(t=cut(d,0),pc=pc/100,o=opening[0]/100,
        c=opening[1]/100,h=opening[2]/100,l=opening[3]/100,v=opening[4],a=opening[5]),
        quote_time(rows[0]['received']))
    if abs((opening[1]/pc-1)*100-r['auction_pct'])>.05:
        raise ValueError('竞价涨幅与开盘价不一致')
    lo,hi=feed.fen(limits['l']),feed.fen(limits['h'])
    if any(a[2]>hi or a[3]<lo for a in data):
        raise ValueError('分钟触及规则外价格')
    b=s['breadth'].get(t.strftime('%H:%M'),{})
    warm=2*b['up']>b['n'] if b.get('ok') else None
    for mode,track in s['tracks'][k].items():
        if track.get('want')!=i:
            continue
        if mode==LEADER and i==15:
            peer=leadership.resonance(r['board']['identity'],s.get('changes',{}),b)
            if not peer:
                continue
            r['board']['peer_check']=peer
            if not peer['confirmed']:
                track.pop('want')
                track.update(status='结束',reason='领涨后的同行未同步走强')
                s['events'].append(dict(code=k,strategy=mode,quote=t.isoformat(),
                                        state='结束',reason=track['reason'],at=at.isoformat()))
                continue
        if mode==DUAL and i in GATES and warm is None:
            continue
        if mode!=PULL and i==5 and not track.get('first'):
            track['first']=at.isoformat()
        try:
            reason=advance(track,mode,data,d,pc,lo,hi,at,warm)
        except ValueError as exc:
            track['want']=i
            _stop(s,k,at,str(exc),mode)
            continue
        issued=track.get('ready',False)
        status='信号' if issued and r['formal'] else '仅观察' if issued else '等待' if 'want' in track else '结束'
        track.update(status=status,reason=reason)
        proof=dict(code=k,strategy=mode,quote=t.isoformat(),received=received.isoformat(),
                   at=at.isoformat(),reason=reason)
        s['events'].append(dict(**proof,state=status,source=rows[-1]['source']))
        if not issued:
            continue
        ident=f'{d}:{k}:{mode}'
        target=s['signals'] if r['formal'] else s['observations']
        if any(x['id']==ident for x in target):
            continue
        trigger=dict(setup=mode, signal_at=track.get('first_validation_at',track['signal_at']),
                     confirmed_at=track['signal_at'],reference=track['anchors'][-1]/100,
                     anchors=[p/100 for p in track['anchors']],score=r['score'],auction_at=r['auction_at'],
                     auction_id=r['auction_id'],formal_id=r.get('signal_id'),board=r.get('board'))
        target.append(dict(**proof,id=ident,day=d,name=r['name'],rank=r['rank'],price=data[i][1]/100,
                           lots=data[i][4],trigger=trigger,limits=limits,formal=r['formal']))


async def _fill(s, codes, i, allow_remote):
    day=s['day']
    t=cut(day,i)
    at=feed.clock()
    try:
        local=await asyncio.wait_for(feed.local(day,codes,t,at),3)
    except (TimeoutError,OSError,SQLAlchemyError):
        # No fail-open on a broken local proof chain.
        return
    sem=asyncio.Semaphore(2)

    async def one(k):
        points=s['minutes'][k]
        if local.get(k) is None:
            _stop(s,k,feed.clock(),'本地分钟冲突')
            return
        try:
            feed.merge(points,local[k])
            if not allow_remote or _sequence(s,k,i):
                return
            async with sem:
                stamp=feed.clock()
                key=k+':'+str(i)
                attempts=s['attempts'].get(key,[])
                if (len(attempts)>=2 or not 8+(22 if attempts else 0)<=(stamp-t).total_seconds()<=45
                        or (attempts and stamp-quote_time(attempts[-1]['at'])<timedelta(seconds=10))
                        or (s.get('cooldown') and stamp<quote_time(s['cooldown']))):
                    return
                start=next(n for n in range(i+1) if str(n) not in points)
                if i-start>=60:
                    _stop(s,k,stamp,'断档超出分钟接口能力')
                    return
                # At most two attempts per code per cut with a shared two-slot limit.
                event=dict(at=stamp.isoformat(),start=start)
                s['attempts'].setdefault(key,[]).append(event)
                s['remote_calls']+=1
                extra,status=await feed.backstop(k,day,start,i,5)
                event['status']=status
                if status in ('429','60036','401','403','token_missing'):
                    delay=60 if status in ('429','60036') else 3600
                    s['cooldown']=(feed.clock()+timedelta(seconds=delay)).isoformat()
                feed.merge(points,extra)
        except (ValueError,TypeError,OverflowError,KeyError):
            _stop(s,k,feed.clock(),'分钟来源、价格或数量冲突')

    await asyncio.gather(*(one(k) for k in codes))


async def collect(state, now, calendar, *, allow_remote=True, preview_only=False, observation_only=False):
    """Advance only the current live date. Never translate a missed cut into a later signal."""
    if not now.tzinfo:
        raise ValueError('shadow clock requires timezone')
    now=now.astimezone(SH)
    day=now.date().isoformat()
    days=sorted({d for x in calendar if (d:=source_date(x)) and d<=day})
    if now.weekday()>=5 or day not in days or len(days)<2 or feed.clock().date()!=now.date():
        return state
    if state.get('day','')>day:
        raise ValueError('shadow clock moved backwards')
    if state.get('day')!=day:
        state.clear()
        state.update(_day(day))
    s=state
    if s['finished'] or now<cut(day,-4):
        return s
    if 'frozen_at' not in s and now<cut(day,0):
        try:
            book=await asyncio.wait_for(feed_pool.read(day,days,now),4)
            seen=feed.clock()
            if book is not None and seen<cut(day,0):
                if preview_only:
                    book['roster']={k:dict(r,formal=False) for k,r in book['roster'].items()
                                    if leadership.verified(r.get('board'),k,day)}
                _install(s,book,seen)
                if preview_only and not s['tracks']:
                    s.update(status='暂无符合龙头首阴与竞价要求的股票',finished=seen.isoformat())
        except (ValueError,KeyError,TypeError,SQLAlchemyError,TimeoutError,OSError):
            s['status']='竞价冻结凭据待核'
        return s
    if not s.get('frozen_at'):
        s['status']='盘前未取得正式名单，不补信号'
    for i in GATES:
        t=cut(day,i)
        if i==10 or any(v.get(mode,{}).get('want')==i for v in s['tracks'].values() for mode in (DUAL,LEADER)):
            await _breadth(s,t,feed.clock(),observation_only)
    check=cut(day,15)
    batch=s['breadth'].get('09:45',{})
    if batch.get('ok') and check<=feed.clock()<=check+feed.SPAN:
        peers=_peers(s)
        if peers and 'changes' not in s:
            try:
                s['changes']=await asyncio.wait_for(feed.peer_changes(check,batch,peers),2)
            except (TimeoutError,OSError,SQLAlchemyError):
                pass
    at=feed.clock()
    due=set()
    for k,modes in s['tracks'].items():
        for mode,tr in modes.items():
            if 'want' not in tr:
                continue
            t=cut(day,tr['want'])
            if at>t+feed.SPAN:
                why='本轮资料不齐或超时'
                if mode==LEADER and tr['want']==15 and not s['roster'][k]['board'].get('peer_check'):
                    why='09:45同行或全市场截面缺证'
                _stop(s,k,at,why,mode)
            elif at>=t:
                due.add(k)
    if due:
        codes=sorted(due,key=lambda k:s['roster'][k]['rank'])
        i=int((at-cut(day,0)).total_seconds()//60)
        await _fill(s,codes,i,allow_remote)
        at=feed.clock()
        pending_higher = False
        for k in codes:
            # A later rank must not win solely because its transport completed
            # earlier. Keep higher-ranked active price checks eligible until
            # the last minute poll, then expire any unverified higher rank.
            execution = any(v.get('want') == i and v.get('checks')
                            for v in s['tracks'][k].values())
            if execution and pending_higher:
                continue
            if not _sequence(s, k, i) and execution:
                if at < cut(day, i) + timedelta(seconds=50):
                    pending_higher = True
                else:
                    _stop(s, k, at, '验价时未及时取得分钟')
                continue
            if _sequence(s,k,i):
                try:
                    _apply(s,k,i,at)
                except (ValueError,KeyError,TypeError,OverflowError) as exc:
                    _stop(s,k,at,str(exc) if isinstance(exc,ValueError) else '核验异常')
    if at>cut(day,10)+feed.SPAN and not any('want' in tr for modes in s['tracks'].values() for tr in modes.values()):
        s['finished']=at.isoformat()
        if s['tracks']:
            s['status']='完成，部分缺证' if any(e['state']=='缺证' for e in s['events']) else '完成'
    return s
