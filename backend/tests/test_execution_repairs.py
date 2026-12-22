import copy
import os
from datetime import datetime

import pytest
from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH
from app.services.execution_audit import summarize
from app.services.live_inputs import corroborated_limits
from app.services.paper_account import market_gate

DAY='2026-11-19'
NOW=datetime(2026,11,19,10,51,30,tzinfo=SH)

def inputs():
    instrument={'ii':'002843','name':'泰嘉股份','od':'2017-01-20','pk':.01,'is':0,'pc':15.76,'up':17.34,'dp':14.18}
    quote={'t':DAY+' 10:51:09','yc':17.34,'p':16.08,'o':16.56,'h':16.6,'l':15.61,'v':345500,'pc':-7.2664}
    ev={
        'basic_trade_calendar':{'payload':['2026-11-12','2026-11-13','2026-11-16','2026-11-17','2026-11-18',DAY]},
        'basic_stock_list':{'status':'ready','fetched_at':NOW,'payload':[{'dm':'002843.SZ','mc':'泰嘉股份'}]},
        'stockpool_strong':{'status':'ready','fetched_at':NOW,'payload':[{'dm':'002843','ztp':19.07}]}}
    return instrument,quote,ev

def test_formula_uses_current_previous_close_and_records_corroboration():
    instrument,quote,ev=inputs()
    r=corroborated_limits(instrument,quote,'002843',DAY,NOW,ev)[0]
    assert (r['h'],r['l'])==(19.07,15.61)
    assert r['source']=='rule_crosschecked_pool' and r['quote_at']==quote['t']
    assert r['pool_checks'][0]['upper']==19.07 and r['h']!=instrument['up']

@pytest.mark.parametrize('case',['stale_quote','wrong_day','future_pool','stale_pool','local_pool','no_pool','conflict','bad_ohlc','new_listing','suspended','wrong_code','wrong_name','special','no_calendar','bad_pct','no_volume'])
def test_formula_does_not_guess_special_or_uncorroborated_limits(case):
    i,q,e=inputs()
    if case=='stale_quote':q['t']=DAY+' 10:45:00'
    if case=='wrong_day':q['t']='2026-11-18 10:51:09'
    if case=='future_pool':e['stockpool_strong']['fetched_at']=datetime(2026,11,19,10,52,tzinfo=SH)
    if case=='stale_pool':e['stockpool_strong']['fetched_at']=datetime(2026,11,19,10,40,tzinfo=SH)
    if case=='local_pool':e['stockpool_strong']['status']='local'
    if case=='no_pool':del e['stockpool_strong']
    if case=='conflict':e['stockpool_broken_board']={**e['stockpool_strong'],'payload':[{'dm':'002843','ztp':19.08}]}
    if case=='bad_ohlc':q['h']=20
    if case=='new_listing':i['od']='2026-11-18'
    if case=='suspended':i['is']=1
    if case=='wrong_code':i['ii']='002844'
    if case=='wrong_name':i['name']='旧名称'
    if case=='special':i['name']=e['basic_stock_list']['payload'][0]['mc']='ST测试'
    if case=='no_calendar':e['basic_trade_calendar']['payload']=[]
    if case=='bad_pct':q['pc']=7
    if case=='no_volume':q['v']=0
    assert not corroborated_limits(i,q,'002843',DAY,NOW,e)

def test_diagnostics_count_stocks_separately_from_repeated_checks_and_exclude_close():
    d={'code':'002843','name':'泰嘉股份','signal_id':1,'state':'waiting','reason':'当日涨跌停价待核验'}
    a={'day':DAY,'asof':DAY+'T10:51:00+08:00','entry_until':'11:30','market':{'allowed':True},'decisions':[d],'buys':0}
    late={**a,'asof':DAY+'T17:30:00+08:00'}
    result=summarize([a,copy.deepcopy(a),late,{'asof':DAY+'T10:51:00+08:00'}])[0]
    assert (result['rounds'],result['triggered'],result['data_block_checks'])==(2,1,2)
    assert result['blockers'][0]['kind']=='data' and result['market_pass_rounds']==2

def test_postclose_market_is_inactive_not_a_data_outage():
    result=market_gate({},datetime(2026,11,19,17,30,tzinfo=SH))
    assert not result['allowed'] and not result['data_issue'] and not result['active']


def test_corroborated_limits_complete_paper_entry_without_changing_risk_rules():
    from app.services import paper_account as account,dynamic_entry
    i,q,e=inputs();q.update(p=18.1,o=17.9,h=18.15,l=17.8,pc=(18.1/17.34-1)*100)
    start=NOW.replace(hour=9,minute=0)
    state=account.initial(start);state['rules'].update(version=dynamic_entry.VERSION,effective_at=start.isoformat())
    candidate=dict(id=1,code='002843',name='泰嘉股份',trade_date=DAY,strategy=dynamic_entry.STRATEGY,created_at=start.replace(minute=30),evidence={'previous_date':'2026-11-18','source_frozen_at':'2026-11-18T17:30:00+08:00'})
    rows=[dict(t=DAY+' '+t+':00',o=o,c=c,h=max(o,c)+.02,l=min(o,c)-.02,v=v,sf=0) for t,o,c,v in [('10:35',17.8,17.9,100),('10:40',17.9,18,100),('10:45',18,17.9,100),('10:50',17.9,18.1,150)]]
    packet=dict(quote=q,minutes=rows,minutes_observed_at=NOW,limits=corroborated_limits(i,q,'002843',DAY,NOW,e),sector={'allowed':True})
    after,d=account.advance(state,NOW,[DAY],[candidate],{'002843':packet},{'allowed':True})
    assert d['buys']==1 and after['orders'][0]['price']==18.1 and after['orders'][0]['evidence']['limits']['source']=='rule_crosschecked_pool'
    assert after['positions'][0]['cost']<=20000 and after['cash']<100000
    rejected,_=account.advance(state,NOW,[DAY],[candidate],{'002843':packet},{'allowed':False,'reason':'市场上涨占比不足35%'})
    assert not rejected['orders']

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_failed_refresh_preserves_evidence_time_and_failure_is_still_audited():
    from app.services import workbench as wb
    try:
        await wb.save_evidence('market_snapshot_all',DAY,{'ok':True,'data':[{'dm':'002843','t':DAY+' 10:51:00','p':16.08}]})
        before=(await wb.evidence(DAY))['market_snapshot_all']
        await wb.save_evidence('market_snapshot_all',DAY,{'ok':False,'code':429,'data':None,'_meta':{'remoteCalls':0,'retryAfterSeconds':15}})
        after=(await wb.evidence(DAY))['market_snapshot_all']
        assert after['payload']==before['payload'] and after['fetched_at']==before['fetched_at'] and after['status']=='local'
        async with engine.connect() as c:
            row=(await c.execute(text("SELECT status,payload FROM wb_evidence_history WHERE api='market_snapshot_all' AND trade_date=:d ORDER BY id DESC LIMIT 1"),{'d':DAY})).mappings().one()
        assert row['status']=='error' and row['payload']['remote_calls']==0
        await wb.save_evidence('market_snapshot_all',DAY,{'ok':True,'data':[{'dm':'002843','t':DAY+' 10:52:00','p':16.1}]})
        assert (await wb.evidence(DAY))['market_snapshot_all']['status']=='ready'
    finally:
        async with engine.begin() as c:
            for table in ('wb_evidence','wb_evidence_history'):
                await c.execute(text('DELETE FROM '+table+" WHERE api='market_snapshot_all' AND trade_date=:d"),{'d':DAY})
        await engine.dispose()
