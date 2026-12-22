import copy
from datetime import datetime
import trial_v2 as r
from factors import measure,accept
import pytest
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
    x=r.lane(s,t(a,"14:30:00"),mode)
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

def test_scores():
    g=list(range(11))
    a1={k:(1,200) for k in g};b1={k:(-1,150) for k in g}
    v=measure(0,g,a1,b1,{0:30})
    assert v['peers']==10 and v['score']==3 and accept(v,'三项')
    assert not accept(measure(0,g,a1,b1,{}),'双项')
    assert not accept(measure(0,g[:-1],a1,b1,{0:30}),'双项')
    assert not accept(measure(0,g,a1,a1,{0:30}),'三项')

@pytest.mark.parametrize('kind',r.LANES)
def test_timing(kind):
    z=create(kind)
    z['breadth']={b:breadth(b),c:breadth(c),d:breadth(d)}
    assert r.ready(z,b,days,t(b,'10:00:00'))==(kind=='独立观测')
    z['won']=c
    if kind!='独立观测':assert not r.ready(z,c,days,t(c,'10:01:00'))
    assert r.ready(z,d,days,t(d,'10:00:00'))
    assert r.ready(z,d,days,t(d,'09:40:35'))==(kind=='前日双项')
    z['breadth'][d]=breadth(d,2500)
    assert r.ready(z,d,days,t(d,'10:01:00'))==(kind=='前日双项')
    assert not r.ready(z,d,days,t(d,'11:30:00'))

@pytest.mark.parametrize('kind',r.LANES)
def test_lot_exit_and_freeze(kind):
    z=create(kind);z['won']=b;z['breadth']={c:breadth(c),d:breadth(d)}
    x,p=fixture()
    import json
    p=json.loads(json.dumps(p).replace(b,d))
    x.update(trade_date=d,created_at=t(d,'09:30:00'))
    x['evidence'].update(previous_date=c,source_frozen_at=t(c,'17:00:00').isoformat())
    at=t(d,'11:01:00')
    info=dict(day=d,received=t(d,'09:29:00').isoformat(),stocks={'600001':dict(score=3)})
    assert not r.select(z,at,days,[x],{})
    assert not r.select(z,at,days,[x],dict(info,received=t(e).isoformat()))
    chosen=r.select(z,at,days,[x],info)
    assert chosen
    def step(at,cs,pkt):
        r.run_books(z,at,days,cs,{'600001':pkt},{'allowed':True},{'status':'ready','items':[]})
    step(at,chosen,p)
    assert r.holding(z['books']['recovery'])[0]['shares']==200
    for day in (d,e):
        step(t(day,'14:10:00'),[],dict(quote=dict(t=day+' 14:10:00',p=11.3,h=11.4,l=10,v=2000),limits=[dict(t=day,h=11.4,l=9.3)]))
        assert bool(r.holding(z['books']['recovery']))==(day==d)
    assert z['phase']==('continuous' if kind=='独立观测' else 'review')
    if kind!='独立观测':assert not r.active(z)
def test_write_guard():
    with pytest.raises(RuntimeError):r.select_only(None,None,'UPDATE wb_sim_account SET state=NULL',None,None,None)

def test_post_breadth_signal(monkeypatch):
    z=create('独立观测');x,p=fixture();at=t(b,'11:01:00')
    assert r.fresh_signals([x],z,{'600001':p},at)
    monkeypatch.setattr(r.dyn,'signal',lambda *a,**kw:dict(bar=dict(t=b+' 09:40:00')))
    assert not r.fresh_signals([x],z,{'600001':p},at)

def test_not_yet_eligible():
    z=create('二次确认双项')
    assert r.active(z)==['observer']
    z['won']=b
    assert not r.ready(z,b,days,t(b,'10:00:00'))
    assert not r.ready(z,c,days,t(c,'10:00:00'))
