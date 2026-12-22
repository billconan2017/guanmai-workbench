from pathlib import Path
import sys
from datetime import date,timedelta
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.services import diary_validation as dv
from app.routers.workbench import router

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
from diary_samples import classify
from study_diary_fills import entry,exits,FEES,costs,sized


def segment(phase,group,up=10,seal=64):
    return dict(info=dict(phase=phase,limit_up=up,seal_rate=seal),sectors={'a':group,'b':group},
                levels={'000001':1,'600001':2,'600002':3})


def test_combinations_no_future_data_or_repeated_sector_count():
    t=segment('升温',{'000001','600001','600002'})
    y=segment('冰点',{'600001'},8,60)
    p=segment('分歧',{'600001'})
    a=classify(t,y,p)
    assert len(a)==4
    assert a['repair','600001']=={'a','b'}
    assert a['second','600001']=={'a','b'}
    assert ('second','600002') not in a
    assert not any(k[0]=='repair' for k in classify(t,segment('冰点',{'600001'},12,60),p))
    t['info']['phase']='退潮'
    assert ('new','000001') in classify(t,y,p)
    assert ('new','600001') not in classify(t,y,p)
    c=classify(t,p,segment('高潮',set()))
    assert ('leader','600002') in c and ('leader','600001') not in c


def raw(price=10):
    bar=[price,price,price,price,10000,price*1000000]
    return dict(pc=10,up=11,down=9,raw=list(bar),bars={t:list(bar) for t in ['09:30','09:31','09:32','15:00']})


def buy(x,mode='open'):
    return entry('000001',raw(11),x,mode)


def test_exact_fee_and_lot_rule():
    _,t=buy(raw())
    assert t['qty']==900 and t['buy_fee']==14.09
    assert sized(60,'688001')==0
    assert sized(60,'600001')==100
    assert costs(9000,'sell',FEES)==18.59


def test_no_auction_after_observing_open_and_no_queue_fiction():
    assert buy(raw(11),'auction')[0]=='触涨停不排队'
    assert buy({'halt':True})[0]=='停牌'
    x=raw()
    x['raw'][2]=10.5
    x['bars']['09:32']=[10.05,10.45,10.5,10.02,10000,10_220_000]
    assert buy(x)[1]['price']==10.22
    assert buy(x,'auction')[1]['price']==10
    x['bars']['09:32'][4:]=[100,102200]
    assert buy(x)[0]=='超成交量上限'
    x['raw'][3]=9.5
    x['bars']['09:31']=[10,9.8,10,9.6,10000,9800000]
    assert buy(x)[0]=='首分钟低于竞价'
    assert buy(x,'auction')[0]=='模拟成交'


def test_no_unverified_vendor_values():
    x=raw()
    x['bars'].pop('09:30')
    assert buy(x)[0]=='竞价未核'
    x=raw()
    x['rank']=['09:26',1,0]
    assert buy(x)[0]=='竞价成交额冲突'
    x=raw()
    x['bars']['09:30'][5]+=2000
    assert buy(x)[0]=='竞价未核'


DAYS=[(date(2026,11,2)+timedelta(days=x)).isoformat() for x in range(19) if x%7<5]


def test_t_plus_one_halts_limits_and_resets():
    quotes={d:{'000001':raw()} for d in DAYS}
    t=buy(raw())[1]
    def results():
        return exits(DAYS,quotes,'000001',0,t)
    initial=results()
    assert len(initial)==10 and initial[0]['date']==DAYS[1] and initial[-1]['date']==DAYS[10]
    assert initial[0]['net']<0 and initial[0]['stress']<initial[0]['net']
    quotes[DAYS[1]]['000001']={'halt':True}
    assert results()[0]['date']==DAYS[2] and results()[0]['delay']==1
    quotes[DAYS[2]]['000001']=raw(9)
    quotes[DAYS[3]]['000001']=dict(raw(9.5),pc=9,down=8.1,up=9.9)
    assert results()[0]['date']==DAYS[3]
    assert 'net' not in results()[3] and '参照价' in results()[3]['why']
    quotes[DAYS[3]]['000001']=quotes[DAYS[4]]['000001']={'halt':True}
    assert 'net' not in results()[0]


def test_cutoff_never_exposes_later_return_or_delayed_exit():
    row=dict(group='g',entry=DAYS[0],status='模拟成交',code='600001',through=DAYS[11],
             dates=DAYS[1:10]+[DAYS[11]],net=[1]*10,partial=[1]*10,delay=[0]*9+[1],
             stress=[.8]*10,due=DAYS[10],targets=DAYS[1:11])
    x=dv.describe('g',['name','rule'],[row],DAYS[10])
    assert x['common']==0 and x['best'] is None and 'net' not in x['examples'][0]
    y=dv.describe('g',['name','rule'],[row],DAYS[11])
    assert y['common']==1 and y['curve'][-1]['delayed']==1
    z=dict(row,through=None,dates=DAYS[1:10]+[None],partial=[-5]*9+[None])
    comp=dv.describe('g',['name','rule'],[row,z],DAYS[11])
    assert comp['curve'][0]['all_mean']==-2 and comp['curve'][0]['mean']==1
    assert comp['curve'][-1]['unsettled']==1


def test_validation_route_is_local_and_readonly(tmp_path,monkeypatch):
    monkeypatch.setattr(dv,'STUDY_DIR',tmp_path)
    app=FastAPI()
    app.include_router(router)
    client=TestClient(app)
    path='/api/workbench/limit-diary/validation?day=2026-12-11'
    assert client.get(path).json()['status']=='missing'
    assert client.post(path).status_code==405
    assert client.get(path+'&mode=bad').status_code==422
    assert client.get(path+'&source=bad').status_code==422
    assert client.get(path.replace('2026','2999')).status_code==422
