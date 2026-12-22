import copy,sqlite3,json
from datetime import datetime
import pytest
import recovery as r
def t(day,hh='09:40:00'):return datetime.fromisoformat(f'{day}T{hh}+08:00')
days=['2026-12-22','2026-12-23','2026-12-24','2026-12-25','2026-12-28']
a,b,c,d,e=days

def breadth(day,up=2501,n=5000):
    return dict(day=day,t='09:40',ok=True,up=up,n=n,pct=up*100/n,batch='one',asof=t(day).isoformat(),
        first=t(day,'09:39:15').isoformat(),last=t(day,'09:39:25').isoformat(),observed=t(day,'09:39:36').isoformat(),
        received_at=t(day,'09:40:02').isoformat())

def create(mode='first'):
    s=r.pa.initial(t(a));s.update(cash=8400.00,opening_equity=8900.00,peak_equity=10200.00)
    s['rules'].update(version=r.dyn.VERSION,effective_at=t(a,'09:00:00').isoformat(),max_weight=1.,
          max_exposure=1.,max_positions=1,daily_entries=1,allocation='single-cash-v1',initial_cash=10000)
    orig=copy.deepcopy(s)
    x=r.seed(s,t(a,'14:30:00'),mode)
    assert s==orig
    return x

def fixture():
    def bar(hm,o,price,v=100):
        return dict(t=b+' '+hm+':00',o=o,c=price,h=max(o,price)+.02,l=min(o,price)-.02,v=v,sf=0)
    bars=[bar('10:45',10.1,10.2),bar('10:50',10.2,10.3),bar('10:55',10.3,10.2),bar('11:00',10.2,10.35,150)]
    x=dict(id=1,code='600001',name='测试',strategy=r.dyn.STRATEGY,trade_date=b,created_at=t(b,'09:30:00'),
       evidence=dict(previous_date=a,source_frozen_at=t(a,'17:00:00').isoformat(),opening_eligible=False))
    p=dict(minutes=bars,minutes1=[],minutes_observed_at=t(b,'11:01:00').isoformat(),quote=dict(t=b+' 11:01:00',p=10.36,yc=10,pc=3.6,v=100,h=10.4,l=10),
        sector={'allowed':True},entry_validation={'issue':'','limits':[dict(t=b,h=11,l=9)]})
    return x,p

def enter(s,issue='ok'):
    x,p=fixture()
    if issue=='none':p.pop('entry_validation')
    if issue=='veto':p['entry_validation']['issue']='停牌'
    if issue=='stale':p['quote']['t']=b+' 10:50:00'
    if issue=='risk':s['books']['observer'].update(open_day=b,opening_equity=9000.)
    assert r.eligible_quotes([x],{'600001':p},t(b,'11:01:00'))==['600001']
    r.run_books(s,t(b,'11:01:00'),days,[x],{'600001':p},{'allowed':True},{'status':'ready','items':[]})
    return s['books']['observer']

@pytest.mark.parametrize('issue',['none','veto','stale','risk'])
def test_fails_closed(issue):assert not enter(create(),issue)['orders']

def test_exits_t1_idempotent_and_reentry():
    s=create('net')
    assert r.holding(enter(s))[0]['shares']==800
    assert len(enter(s)['orders'])==1
    def mark(day):
        inputs=dict(quote=dict(t=day+' 14:10:00',p=11.3,h=11.4,l=10,v=2000),limits=[dict(t=day,h=11.4,l=9.3)])
        r.run_books(s,t(day,'14:10:00'),days,[],{'600001':inputs},{'allowed':True},{})
    mark(b);assert not s['won']
    mark(c);assert s['won']==c
    ob=s['books']['observer']
    assert not r.holding(ob) and ob['cash']>8400.00
    assert ob['cash']==round(8400.00+ob['positions'][0]['pnl'],2)
    assert s['books']['recovery']['cash']==8400.00 and not s['books']['recovery']['orders']
    s['breadth']={b:breadth(b),c:breadth(c)}
    r.unlock(s,c,days,t(c));assert s['phase']=='watch'
    r.unlock(s,d,days,t(d));assert s['phase']=='resumed'
    r.unlock(s,d,days,t(d));assert len(s['events'])==2
    s['books']['recovery']['cash']=7500
    r.after(s,'recovery',s['books']['recovery'],t(d));assert s['phase']=='manual_review'

@pytest.mark.parametrize('spec',[{'up':2500},{'n':4499},{'received_at':t(c,'09:40:56').isoformat()},{'batch':''},{'first':None}])
def test_rejects_market(spec):
    s=create();s['won']=b
    k=breadth(c);k.update(spec);k['pct']=100*k['up']/k['n']
    s['breadth'][c]=k
    r.unlock(s,d,days,t(d));assert s['phase']=='watch'

def test_two_days():
    s=create('two');s['won']=b;s['breadth'][c]=breadth(c)
    r.unlock(s,d,days,t(d));assert s['phase']=='watch'
    s['breadth'][d]=breadth(d)
    r.unlock(s,e,days,t(e));assert s['phase']=='resumed'

def test_win_is_not_net_win():
    for mode in ('first','net'):
        s=create(mode)
        sample={'cash':8100,'positions':[{'closed_at':t(c).isoformat(),'buy_day':b,'pnl':80,'code':'600001'}]}
        r.after(s,'observer',sample,t(c));assert bool(s['won'])==(mode=='first')

def test_sql_guard():
    r.select_only(None,None,'WITH x AS (SELECT 1) SELECT * FROM x',None,None,None)
    with pytest.raises(RuntimeError):r.select_only(None,None,'UPDATE example SET v=1',None,None,None)

def test_end_to_end_intraday(monkeypatch,tmp_path):
    s=dict(first=create(),net=create('net'),two=create('two'),session={'state':'open'},production={'equity':8400.00,'holdings':0})
    x,p=fixture()
    at=t(b,'11:01:12')
    monkeypatch.setattr(r,'ROOT',tmp_path)
    async def load(*args):return [x],{'600001':{'minutes':p['minutes'],'minutes1':[],'minutes_observed_at':p['minutes_observed_at']}}
    async def blank(*args):return {}
    async def gateway(api,params,**kw):
        assert api=='market_quote_multi' and params['stock_codes']=='600001'
        return {'ok':True,'data':[dict(p['quote'],code='600001')]}
    def validate(packets,cs,*args):packets['600001']['entry_validation']=p['entry_validation']
    monkeypatch.setattr(r,'now',lambda:at)
    monkeypatch.setattr(r,'inputs',load)
    monkeypatch.setattr(r,'read_ev',blank)
    monkeypatch.setattr(r.liangmai,'connect',blank)
    monkeypatch.setattr(r.liangmai,'call',gateway)
    monkeypatch.setattr(r,'snapshot_records',lambda rows:rows)
    monkeypatch.setattr(r.dyn,'sector_gate',lambda *args:{'allowed':True})
    monkeypatch.setattr(r.pa,'market_gate',lambda *args:{'allowed':True})
    monkeypatch.setattr(r.disclosure_guard,'screening',lambda *args:{'status':'ready','items':[]})
    monkeypatch.setattr(r.check,'recheck',validate)
    r.asyncio.run(r.step(s,b,days,at))
    assert not s['issues']
    assert s['first']['books']['shadow_10000']['orders'][0]['shares']==900
    assert s['net']['books']['observer']['orders'][0]['shares']==800
    assert not s['two']['books']['recovery']['orders']
    with sqlite3.connect(tmp_path/'db') as db:
        db.execute('create table ledger(k integer primary key,v text)')
        db.execute('create table ticks(k text primary key,v text)')
        key=b+' 11:01'
        r.save(db,key,s)
        with pytest.raises(sqlite3.IntegrityError):r.save(db,key,s)
        restored=json.loads(db.execute('select v from ledger').fetchone()[0])
        assert restored['first']['books']['shadow_10000']['cash']==s['first']['books']['shadow_10000']['cash']
        assert (tmp_path/'影子账户.md').exists()
        assert len(restored['net']['books']['observer']['orders'])==1

def test_clock_reference():
    s=create()
    s['won']=c;s['breadth'][c]=breadth(c)
    r.unlock(s,d,days,t(d))
    book=s['books']['recovery']
    for price,stamp in [(10555.,t(d)),(10250.,t(d,'15:01:00'))]:
        book['cash']=price
        r.after(s,'recovery',book,stamp)
    assert not s['protected'] and s['high']==10555.
    assert s['recover_peak']==10200.00
