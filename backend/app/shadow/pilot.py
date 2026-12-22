"""Read-only acceptance of the dated observers, before transferring one confirmed ledger.

Independent experiments provide audit evidence only. The only transferable fill is
the contemporaneous order in choice.json, never a reconstructed or observer fill.
"""
from datetime import timedelta
import json
from pathlib import Path
import re

from app.services.data_evidence import SH, quote_time
from app.services import paper_account, paper_periods
from app.shadow import ledger


FILES = ('four', 'joint', 'reclaim', 'dual', 'choice')
DUAL, PULL, _ = ledger.STRATEGIES
OLD_PULL = '正式池回踩'
WINDOW = timedelta(seconds=55)
GATE = '受限影子加广度'


def _clock(day, hm):
    return quote_time(f'{day} {hm}:00' if len(hm) == 5 else f'{day} {hm}')


def _cut(day, i):
    return _clock(day, '09:30') + timedelta(minutes=i)


def _need(value):
    if not value:
        raise ValueError('证据未通过')


def _timely(day, i, received, at):
    t = _cut(day, i)
    _need(t <= quote_time(received) <= quote_time(at) <= t + WINDOW)


def _bars(seq, n):
    _need(len(seq) == n+1)
    for o, c, h, l, v, a in seq:
        _need(all(type(x) is int for x in (o, c, h, l, v, a))
              and 0 < l <= min(o, c) <= max(o, c) <= h and min(v, a) >= 0)
    _need(len(set(seq[0][:4])) == 1)


def _finished(day, now, states):
    for doc in states.values():
        _need(doc['day'] == day and quote_time(doc['finished']).date().isoformat() == day
              and quote_time(doc['finished']) <= now and (doc.get('primary') or doc.get('status')))
    four, joint, rec, dual, choice = [states[k] for k in FILES]
    for doc in (four, joint):
        _need(_clock(day, '09:14:30') <= quote_time(doc['started']) <= _clock(day, '09:16'))
        _need(_clock(day, '10:00') <= quote_time(doc['finished']) < _clock(day, '10:03'))
    _need(quote_time(four['finished']) >= _clock(day, '10:01:15'))
    _need(_clock(day, '09:25') <= quote_time(choice['start']) < _clock(day, '09:30'))
    _need(_clock(day, '11:30:55') <= quote_time(choice['finished']) < _clock(day, '11:32'))
    for k, doc in (('双验', dual), ('回踩', rec)):
        _need(choice['sources'][k] == dict(status=doc['status'], finished=doc['finished']))
        _need(quote_time(doc['batch']) <= quote_time(doc['finished']) <= quote_time(choice['finished']))


def _roster(day, rec, dual, choice):
    members = choice['roster']
    _need(isinstance(members, dict) and members == dual['roster'] == rec['roster'])
    _need(dual['enabled'] is True and dual['strategy'] == DUAL and len(members) <= 10)
    _need(choice['batch'] == rec['batch'] == dual['batch'])
    batch = quote_time(choice['batch'])
    frozen = quote_time(choice['frozen'])
    _need(_clock(day, '09:25') <= batch <= frozen < _clock(day, '09:30'))
    for doc, k in ((dual, 'frozen_at'), (rec, 'started')):
        _need(batch <= quote_time(doc[k]) <= min(frozen, quote_time(doc['finished'])))
        _need(doc['decisions'] == doc['review_count'] and doc['review_count'] >= len(members))
        _need(0 <= doc['missing_auction'] <= doc['decisions'])
    _need(all(dual[k] == rec[k] for k in ('review_count','decisions','missing_auction')))
    _need(not dual['missing_auction'] or dual['missing_auction'] < dual['review_count'])
    _need(sorted(x['rank'] for x in members.values()) == list(range(1,len(members)+1)))
    for code, row in members.items():
        _need(re.fullmatch(r'(?:00|60)\d{4}',code) and row['code']==code and row['name']
              and type(row['rank']) is int and 60 <= row['score'] <= 100
              and 1 <= row['auction_pct'] <= 8 and min(row['auction_order'],row['auction_amount']) >= 0
              and _clock(day,'09:25') <= quote_time(row['received']) <= batch == quote_time(row['created']))


def _independent_cash(doc):
    """Validate an experiment in isolation. Its money cannot fund a choice order."""
    _need(len(doc['orders']) <= 1)
    if not doc['orders']:
        _need(doc['shares'] == 0 and doc['cash'] == ledger.CAPITAL)
        return
    ticket, = doc['orders']
    qty = ticket.get('qty', ticket.get('volume'))
    price = ledger._price(ticket['price'])
    _need(ticket['simulation'] is True and price and type(qty) is int and qty > 0 and qty%100 == 0)
    gross = round(price * qty, 2)
    fee = paper_account.costs(gross, 'buy', ledger.initial()['rules'])
    _need(ticket.get('fees', ticket.get('fee')) == fee and qty == doc['shares']
          and doc['cash'] == round(ledger.CAPITAL - gross - fee, 2) >= 0)


def _independent(day, four, joint, control):
    _need(isinstance(control,str) and re.fullmatch(r"[0-9]{6}",control))
    _need(four['code'] == joint['code'] == control and joint['preflight']=='OK')
    _need(not four['inactive'] and not four['missing'] and not joint['blocked']
          and not joint.get('mark_missing') and not joint.get('revisions_after_fill'))
    _need(joint['comparisons']['联合双验']['phase'] in ('未入选','可试单','放弃'))
    _need(joint['seen'] == sorted(set(joint['seen'])) and joint['seen'][0]==5 and joint['seen'][-1]==30)
    for i in (5,10,15,16,30):
        key = _cut(day,i).strftime('%H:%M:%S')
        r = four['results'][key]
        _need(quote_time(r['asof']) == _cut(day,i))
        _timely(day,i,r['received'],r['received'])
        _bars(four['bars'][key], i)
        _need(any(e.get('cut_ok') and e['key'].startswith(key[:5].replace(':',''))
                  and e['received']==r['received'] for e in four['events']))
    for i in joint['seen']:
        b=joint['bars'][str(i)]
        _need(quote_time(b['asof']) == _cut(day,i))
        _timely(day,i,b['received'],b['received'])
        _bars(b['rows'],i)
        _need(b['rows']==four['bars']['10:00:00'][:i+1])
    _independent_cash(four)
    _independent_cash(joint)
    _need(bool(joint['orders'])==(joint['comparisons']['联合双验']['phase']=='可试单'))
    if joint['orders']:
        order,=joint['orders']
        j=joint['comparisons']['联合双验']['m']
        _need(order['quote_asof']==_cut(day,j).isoformat()
              and joint['bars'][str(j)]['rows'][-1][1]/100==order['price'])
        _timely(day,j,order['received'],order['decision'])
    if four['orders']:
        order,=four['orders']
        _need(order['code']==four['code'] and order['day']==day
              and quote_time(order['quote'])==_cut(day,16)
              and order['at']==four['results']['09:46:00']['received']
              and order['price']==four['bars']['09:46:00'][-1][1]/100)



def _dual(day, dual):
    members=dual['roster']
    _need(dual['status']==('完成' if members else '正式竞价空池'))
    _need(set(dual['tracks'])==set(members))
    _need(dual['seen']==sorted({e['cut'] for e in dual['events']}))
    _need(all(e['code'] in members for e in dual['events']))
    for k, track in dual['tracks'].items():
        _need('want' not in track and track['phase'] in ('未入选','可试单','放弃'))
        expect=5
        result=None
        for e in (x for x in dual['events'] if x['code']==k):
            i=e['cut']
            _need(i==expect and quote_time(e['quote'])==_cut(day,i))
            _timely(day,i,e['received'],e['at'])
            _need(quote_time(e['at'])<=quote_time(dual['finished']))
            if i in (10,15,20,25):
                b=dual['breadth'][str(i)]
                _need(b.get('accepted') is True and b.get('ok') is True and b['n']>=4500
                      and 0<=b['up']<=b['n'] and quote_time(b['asof'])==_cut(day,i)
                      and quote_time(b['observed'])<=quote_time(e['at']))
            result=e['result']
            expect=result['want'] if result['phase']=='等待' else None
        _need(result and expect is None and result['phase']==track['phase'])
        _bars(track['rows'],i)
        match=[x for x in dual['signals'] if x['code']==k]
        _need(len(match)==int(track['phase']=='可试单'))
        if match:
            x=match[0]
            _need(x['strategy']==DUAL and all(x[h]==e[h] for h in ('quote','received','at'))
                  and result['m']==i and not result['opening']
                  and x['price']==track['rows'][i][1]/100==result['price']
                  and x['lots']==track['rows'][i][4]==result['volume'])


def _reclaim(day, rec):
    _need(not rec['pending'] and not rec.get('mark_missing') and len(rec['orders'])<=1)
    _independent_cash(rec)
    if not rec['roster']:
        _need(rec['status']=='正式竞价空池' and not rec['orders'] and not rec['seen'])
        return []
    _need(rec['status'] in ('独立模拟持有，当日不能卖出','窗口结束，未买入','全部失效或缺证'))
    observed=rec['events']
    _need(observed and rec['seen']==sorted(set(rec['seen'])))
    by_code={k:[] for k in rec['roster']}
    for e in observed:
        t=_clock(day,e['minute'])
        i=int((t-_cut(day,0)).total_seconds()/60)
        _need(i in rec['seen'] and e['reason'] and 20<=i<=116 and i%5 in (0,1))
        _timely(day,i,e['received'],e['observed_at'])
        _need(quote_time(e['observed_at'])<=quote_time(rec['finished']))
        by_code[e['code']].append(i)
    for k, indices in by_code.items():
        hist=rec['history'][k]
        _need(hist['pc']>0 and indices==sorted(set(indices)))
        _bars([hist['bars'][str(j)] for j in range(indices[-1]+1)], indices[-1])
        stop=rec['stopped'].get(k)
        if stop:
            _need(stop in ('限价或单一价','偏离确认价','执行涨幅不合格','资金或量能不足')
                  and indices[-1]%5==1)
        final=indices[-1] if stop else rec['orders'][0]['trigger']['m'] if rec['orders'] else 115
        _need([i for i in indices if i%5==0]==list(range(20,final+1,5)))
    if not rec['orders']:
        return []
    o,=rec['orders']
    k=o['code'];i=o['trigger']['m']+1
    bar=rec['history'][k]['bars'][str(i)]
    _need(any(e['code']==k and e['observed_at']==o['trigger']['at'] and e['minute']==_cut(day,i-1).strftime('%H:%M')
              and e.get('setup')=='reclaim' for e in observed))
    _need(o['simulation'] is True and _cut(day,i)==quote_time(o['quote'])>quote_time(o['trigger']['at'])
          and bar[1]/100==o['price'] and i in by_code[k] and 120 in rec['seen'])
    _timely(day,i,o['received'],o['at'])
    _need(any(e['code']==k and e['observed_at']==o['at'] and e['received']==o['received']
              and e['reason']=='独立模拟买入' for e in observed))
    return [dict(o, strategy=OLD_PULL, lots=bar[4], rank=rec['roster'][k]['rank'])]


def _transfer(day, choice, signals):
    """Verify recorded decisions and import the one original fill, without retrading."""
    state=ledger.initial()
    stamp=quote_time(choice['finished'])
    state.update(day=day,last_tick=stamp.isoformat())
    _need(choice['initial']==ledger.CAPITAL and len(choice['orders'])<=1)
    _need(choice['carry'][GATE]['allow'] is True)
    entries=sorted(signals,key=lambda x:(x['quote'],x['rank'],x['code']))
    ids=['|'.join((x['quote'],x['code'],x['strategy']))for x in entries]
    _need(len(ids)==len(set(ids)) and ids==choice['processed']==[r['id'] for r in choice['log']])
    accepted=None
    for signal,log in zip(entries,choice['log']):
        k=signal['code'];row=choice['roster'][k]
        _need((signal['rank'],signal['name'])==(row['rank'],row['name']))
        q,seen,at=[quote_time(signal[f]) for f in ('quote','received','at')]
        t=quote_time(log['decision'])
        _need(q<=seen<=at<=t<=q+WINDOW and t<=stamp and q.date().isoformat()==day
              and '09:42'<=q.strftime('%H:%M')<='11:26')
        p=ledger._price(signal['price'])
        _need(p and signal['lots']>0)
        st=ledger.STRATEGIES[1] if signal['strategy']==OLD_PULL else DUAL
        state['total_triggers'][st]+=1
        qty=paper_periods.lot_size_for_budget(ledger.CAPITAL,p,k,state['rules'])
        selected=not accepted and 0<qty<=signal['lots']
        why='单仓入选' if selected else '已有持仓，仅记录' if accepted else '整手或量能不足'
        _need(log['why']==why)
        state['decisions'].append(dict(signal_id=log['id'],strategy=st,code=k,name=row['name'],
            quote_at=signal['quote'],at=t.isoformat(),rank=row['rank'],
            reason=why,state='bought' if selected else 'blocked'))
        if selected:
            accepted=(signal,log,qty,st)
    if accepted is None:
        _need(choice['status'] in ('未有可执行的择一信号','正式竞价空池'))
        _need(not choice['orders'] and choice['cash']==ledger.CAPITAL and choice['shares']==0)
        return state
    _need(choice['status']=='模拟已买，T+1 锁定')
    x,log,qty,st=accepted
    o,=choice['orders']
    _need(o['simulation'] is True and o['id']==day+'-single' and choice['resume_check'][GATE]['allow'] is True)
    _need(all(o[k]==x[k] for k in ('code','name','rank','strategy','price','quote','received')))
    _need(o['at']==log['decision'] and o['signal_at']==x['at'] and o['qty']==qty==choice['shares'])
    gross=round(qty*o['price'],2)
    fee=paper_account.costs(gross,'buy',state['rules'])
    cost=round(gross+fee,2)
    _need(fee==o['fees'] and cost<=ledger.CAPITAL and choice['cash']==round(ledger.CAPITAL-cost,2))
    common=dict(name=o['name'],code=o['code'],strategy=st,signal_id=log['id'],shares=qty,price=o['price'])
    state['cash']=choice['cash']
    state['orders'].append(dict(**common,id=o['id'],position_id=o['id'],simulation=True,side='buy',
        action='open',rank=o['rank'],at=o['at'],quote_at=o['quote'],received_at=o['received'],
        fees=fee,cash_after=choice['cash'],reason='接续当日上午原模拟成交',evidence=dict(pilot_order=o)))
    pos=dict(**common,id=o['id'],buy_day=day,bought_at=o['at'],cost=cost,rule=state['rules']['version'],
             mark=o['price'],mark_at=o['quote'],high_water=o['price'])
    if choice.get('mark_received'):
        mark=ledger._price(choice.get('mark'))
        t=quote_time(choice['mark_at'])
        _need(mark and quote_time(o['quote'])<=t<=quote_time(choice['mark_received'])<=stamp
              and choice['pnl']==round(choice['cash'] + mark*qty - ledger.CAPITAL,2))
        pos.update(mark=mark,mark_at=t.isoformat(),high_water=max(mark,pos['price']))
    if stamp-quote_time(pos['mark_at'])>timedelta(seconds=120):
        state['stale_codes']=[o['code']]
    state['positions'].append(pos)
    ledger._mark(state)
    return state


def verify(config, now, calendar):
    """Check closed morning evidence, never access a live provider or write a file."""
    day=config['day']
    now=now.astimezone(SH)
    checks={}
    result=dict(day=day,status='waiting',reason='等待午间验收',checks=checks,
                approved_at=None,signals=0,orders=0,roster=0,breadth=None)
    if not _clock(day,'11:32'):
        result.update(status='failed',reason='试验日期无效')
        return result
    if now < _clock(day,'11:32'):
        return result

    def check(key, task):
        try:
            task()
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError, OverflowError):
            checks[key]=False
        else:
            checks[key]=True

    files={}
    for name in FILES:
        def load():
            p=Path(config[name])
            _need(p.is_absolute())
            doc=json.loads(p.read_text(encoding='utf-8'))
            json.dumps(doc, allow_nan=False)
            _need(isinstance(doc,dict) and doc['day']==day and doc.get('finished'))
            files[name]=doc
        check(name,load)
    if len(files)==len(FILES):
        four,joint,rec,dual,choice=[files[k]for k in FILES]
        check('交易日与完成时间',lambda:(_need(day in calendar and _clock(day,'09:30').weekday()<5),
                                        _finished(day,now,files)))
        check('独立对照与联合双验',lambda:_independent(day,four,joint,config.get('control_code')))
        check('正式池冻结',lambda:_roster(day,rec,dual,choice))
        check('正式池双验',lambda:_dual(day,dual))
        def breadth():
            b=choice['breadth']
            _need(b['accepted'] is True and ledger.valid_breadth(b,day))
            _timely(day,10,choice['last_broad'],choice['last_broad'])
            _need(quote_time(b['observed'])<=quote_time(choice['last_broad']))
            result['breadth']=b
        check('09:40广度',breadth)
        signals=[]
        def reclaim():
            signals.extend(_reclaim(day,rec))
        check('正式池回踩',reclaim)
        def account():
            signals.extend(dual['signals'])
            result.update(signals=len(signals),orders=len(choice['orders']),roster=len(choice['roster']))
            state=_transfer(day,choice,signals)
            if all(checks.values()):
                # Transfer exactly the roster verified here, never re-open a mutable pilot file.
                result.update(ledger=state, report=ledger._report(state),
                              snapshot=dict(frozen=choice['frozen'],
                                            roster={k: dict(r, formal=True)
                                                    for k, r in choice['roster'].items()}))
        check('单仓成交与资金',account)
    failed=[k for k,v in checks.items() if not v]
    if failed:
        result.update(status='failed',reason='未通过：'+'、'.join(failed))
    else:
        result.update(status='passed',reason='五路记录与模拟资金已核对',approved_at=now.isoformat())
    return result
