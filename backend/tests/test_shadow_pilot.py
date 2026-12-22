"""Legacy five-file handshake. Test files live only in memory."""
from datetime import datetime, timedelta
import json
from pathlib import Path

import pytest

from app.services import paper_account
from app.services.data_evidence import SH
from app.shadow import ledger, pilot


DAY = '2026-12-14'
CODE = '000002'
NAME = '示例股票'
CONFIG = dict(day=DAY, control_code="600001", **{k:'/read-only/'+k+'.json' for k in pilot.FILES})


def stamp(hm):
    return datetime.fromisoformat(DAY+'T'+hm).replace(tzinfo=SH)


def cut(i, seconds=0):
    return (stamp('09:30')+timedelta(minutes=i, seconds=seconds)).isoformat()


def bars(i):
    return [[1010,1010,1010,1010,1000,1010000]] + [
        [1010,1010,1011,1009,1200,1212000] for _ in range(i)]


def breadth():
    return dict(ok=True, accepted=True, n=5000, up=2600, pct=52., batch='snapshot',
                asof=cut(10),first=cut(10,-25),last=cut(10,-16),observed=cut(10,9))


def make():
    four=dict(day=DAY,code='600001',started=stamp('09:14:51').isoformat(),
              finished=stamp('10:01:22').isoformat(),primary='未过双确认，空仓',inactive=[],
              missing=[],orders=[],events=[],results={},bars={})
    for i in (5,10,15,16,30):
        t=stamp('09:30')+timedelta(minutes=i)
        key=t.strftime('%H:%M:%S')
        four['bars'][key]=bars(i)
        four['results'][key]=dict(asof=DAY+' '+key,received=cut(i,14))
        four['events'].append(dict(key=t.strftime('%H%M')+'09-bar',received=cut(i,14),cut_ok=True))
    joint=dict(day=DAY,code='600001',preflight='OK',started=stamp('09:15:11').isoformat(),
               primary='初强未过',blocked=[],seen=[5,30],finished=cut(30,20),orders=[],
               comparisons={'联合双验':dict(phase='未入选')},
               bars={str(i):dict(rows=bars(i),received=cut(i,14),asof=cut(i))for i in [5,30]})
    batch=stamp('09:26:03').isoformat()
    roster={CODE:dict(code=CODE,name=NAME,rank=1,score=75,auction_pct=1.,auction_order=1e8,
                      auction_amount=5e7,received=stamp('09:26:02').isoformat(),created=batch)}
    common=dict(day=DAY,roster=roster,review_count=12,decisions=12,missing_auction=3,batch=batch)
    dual=dict(**common,enabled=True,status='完成',strategy='正式池双验',frozen_at=stamp('09:26:17').isoformat(),
              tracks={CODE:dict(phase='未入选',pc=1000,rows=bars(5))},seen=[5],signals=[],
              finished=cut(5,27),events=[dict(code=CODE,cut=5,quote=cut(5),received=cut(5,10),
              at=cut(5,23),result=dict(phase='未入选',reason='初强未过'))])
    seen=list(range(20,120,5))
    rec=dict(**common,started=stamp('09:26:18').isoformat(),status='窗口结束，未买入',
             stopped={},orders=[],pending={},seen=seen,finished=cut(115,25),
             history={CODE:dict(pc=1000,bars={str(i):b for i,b in enumerate(bars(115))})},
             events=[dict(minute=cut(i)[11:16],code=CODE,reason='未形成四根连续有效线',
                          received=cut(i,13),observed_at=cut(i,15))for i in seen])
    choice=dict(day=DAY,initial=10000,cash=10000,shares=0,start=stamp('09:25:35').isoformat(),
                status='未有可执行的择一信号',finished=cut(120,56),roster=roster,orders=[],log=[],
                processed=[],batch=batch,carry={pilot.GATE:dict(allow=True)},
                frozen=stamp('09:26:20').isoformat(),breadth=breadth(),last_broad=cut(10,16))
    for item in (four,joint,rec):
        item.update(cash=10000,shares=0)
    return dict(four=four,joint=joint,dual=dual,reclaim=rec,choice=choice)


def order(docs, reclaim=False):
    dual,rec,choice=[docs[k] for k in ('dual','reclaim','choice')]
    qty=900;price=10.10
    fee=paper_account.costs(9090.,'buy',ledger.initial()['rules'])
    i=21 if reclaim else 12
    strategy=pilot.OLD_PULL if reclaim else pilot.DUAL
    if reclaim:
        rec.update(status='独立模拟持有，当日不能卖出',seen=[20,21,30,60,90,120],finished=cut(120,23))
        rec['events']=[dict(rec['events'][0],setup='reclaim'),dict(minute='09:51',code=CODE,reason='独立模拟买入',
                            observed_at=cut(21,23),received=cut(21,10))]
        rec['orders']=[dict(simulation=True,code=CODE,name=NAME,price=price,volume=qty,fee=fee,
                            trigger=dict(m=20,at=cut(20,15),ref=1010),
                            quote=cut(21),received=cut(21,10),at=cut(21,23))]
        rec.update(shares=qty,cash=round(10000-price*qty-fee,2))
    else:
        dual.update(seen=[5,10,11,12],finished=cut(12,25),events=[],breadth={'10':breadth()})
        for m,want in [(5,10),(10,11),(11,12),(12,None)]:
            result=dict(phase='等待',want=want) if want else dict(
                phase='可试单',m=12,opening=False,price=price,volume=1200)
            dual['events'].append(dict(code=CODE,cut=m,quote=cut(m),received=cut(m,10),
                                       at=cut(m,23),result=result))
        dual['tracks'][CODE].update(phase='可试单',rows=bars(12))
        dual['signals'].append(dict(strategy=strategy,code=CODE,rank=1,name=NAME,price=price,lots=1200,
                                    quote=cut(i),received=cut(i,10),at=cut(i,23)))
    ident='|'.join((cut(i),CODE,strategy))
    choice.update(cash=round(10000-price*qty-fee,2),shares=qty,processed=[ident],
                  log=[dict(id=ident,decision=cut(i,24),why='单仓入选')],
                  status='模拟已买，T+1 锁定',resume_check={pilot.GATE:dict(allow=True)})
    choice['orders']=[dict(simulation=True,id=DAY+'-single',code=CODE,name=NAME,rank=1,
                            strategy=strategy,qty=qty,price=price,fees=fee,at=cut(i,24),
                            quote=cut(i),received=cut(i,10),signal_at=cut(i,23),matched_top_rank=True)]


@pytest.fixture
def source(monkeypatch):
    docs=make()
    def get(now='11:32'):
        docs['choice']['sources']={k:dict(finished=docs[f]['finished'],status=docs[f]['status'])
                                   for k,f in [('双验','dual'),('回踩','reclaim')]}
        return pilot.verify(CONFIG,stamp(now),[DAY])
    def read(file, **kwargs):
        if file.stem not in docs:raise FileNotFoundError
        return json.dumps(docs[file.stem])
    monkeypatch.setattr(Path,'read_text',read)
    return docs,get


def test_wait_without_inspection_and_valid_no_signal(source):
    docs,get=source
    assert get('11:31:59')['status']=='waiting'
    out=get()
    assert out['status']=='passed',out
    assert out['ledger']['cash']==10000 and out['orders']==out['signals']==0
    assert out['report']['positions']==[] and all(out['checks'].values())


@pytest.mark.parametrize('reclaim',[False,True])
def test_adopt_exactly_one_original_fill_no_replay(source,reclaim):
    docs,get=source
    order(docs,reclaim)
    out=get()
    assert out['status']=='passed',out
    assert out['orders']==out['signals']==out['roster']==1 and out['report']['settled'] is False
    assert out['snapshot']['roster'][CODE]['formal'] is True
    assert out['snapshot']['frozen']==docs['choice']['frozen']
    s=out['ledger'];record=docs['choice']['orders'][0]
    assert s['cash']==docs['choice']['cash'] and ledger.held_codes(s)==[CODE]
    assert s['orders'][0]['at']==record['at'] and s['orders'][0]['fees']==record['fees']
    assert s['orders'][0]['strategy']==ledger.STRATEGIES[int(reclaim)]
    assert s['positions'][0]['shares']==900 and s['positions'][0]['bought_at']==record['at']
    assert s==get()['ledger']
    q=dict(code=CODE,t=stamp('15:00').isoformat(),yc=10.,p=10.2,h=10.5,l=9.8,v=1000)
    _,report=ledger.advance(s,stamp('15:02'),[DAY],packets={CODE:dict(quote=q,received_at=stamp('15:00:02').isoformat())},settle=True)
    assert report['settled'] and report['equity']==round(s['cash']+900*10.2,2)


@pytest.mark.parametrize('issue',['missing','day','clock','batch','rank','status','joint','gap',
                                  'short','breadth','source','missing_cut','no_log','price','fee',
                                  'side','quantity','duplicate','wrong_order','stale','cross'])
def test_bad_evidence_or_ticket_cannot_seed_a_ledger(source,issue):
    docs,get=source
    order(docs)
    c=docs['choice'];o=c['orders'][0];r=docs['reclaim'];a=docs['dual']
    if issue=='missing':del docs['four']
    if issue=='day':c['day']='2026-12-15'
    if issue=='clock':c['finished']=cut(30)
    if issue=='batch':r['batch']=stamp('09:27').isoformat()
    if issue=='rank':o['rank']=2
    if issue=='status':a['status']='完成，部分缺证'
    if issue=='joint':docs['joint']['comparisons']['联合双验']['phase']='缺证'
    if issue=='gap':r['stopped'][CODE]='分钟断档'
    if issue=='short':r['events'].pop()
    if issue=='breadth':c['breadth']['n']=4000
    if issue=='source':c['breadth']['observed']=cut(10,58)
    if issue=='missing_cut':docs['four']['results'].pop('09:45:00')
    if issue=='no_log':c['log']=[]
    if issue=='price':o['price']=10.22
    if issue=='fee':o['fees']+=.01
    if issue=='side':o['simulation']=False
    if issue=='quantity':o['qty']=1000
    if issue=='duplicate':c['orders'].append(dict(o))
    if issue=='wrong_order':a['tracks'][CODE]['rows'][12][1]+=1
    if issue=='stale':a['signals'][0]['at']=cut(12,56)
    if issue=='cross':c['cash']=10000
    out=get()
    assert out['status']=='failed' and out['approved_at'] is None and 'ledger' not in out


def test_empty_but_materialised_pool_does_not_require_per_stock_signals(source):
    docs,get=source
    docs['dual'].update(roster={},seen=[],events=[],tracks={},status='正式竞价空池')
    docs['reclaim'].update(roster={},seen=[],history={},events=[],status='正式竞价空池')
    docs['choice'].update(roster={},status='正式竞价空池')
    assert get()['status']=='passed'
    docs['dual']['missing_auction']=docs['reclaim']['missing_auction']=12
    assert get()['status']=='failed'


def test_independent_buy_cannot_be_added_to_choice(source):
    docs,get=source
    fee=paper_account.costs(100*10.1,'buy',ledger.initial()['rules'])
    docs['four'].update(shares=100,cash=round(10000-1010-fee,2),
        orders=[dict(day=DAY,code='600001',quote=cut(16),at=cut(16,14),price=10.1,fees=fee,
                     simulation=True,qty=100)])
    out=get()
    assert out['status']=='passed' and not out['orders'] and not out['ledger']['positions']
    docs['four']['cash']=10000
    assert get()['status']=='failed'
