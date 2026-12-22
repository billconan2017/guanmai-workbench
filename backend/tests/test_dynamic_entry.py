import copy
import json
import os
from datetime import datetime
import pytest
from sqlalchemy import text
from app.database import engine
from app.services.data_evidence import SH
from app.services import dynamic_entry as dynamic, paper_account as account

DAY='2026-11-16'
def at(hm):return datetime.fromisoformat(DAY+'T'+hm+':00').replace(tzinfo=SH)
def bar(hm,o,c,h=None,l=None,v=100):return dict(t=DAY+' '+hm+':00',o=o,c=c,h=h or max(o,c)+.02,l=l or min(o,c)-.02,v=v,sf=0)
def reclaim():return [bar('10:45',10.1,10.2),bar('10:50',10.2,10.3),bar('10:55',10.3,10.2),bar('11:00',10.2,10.35,v=150)]
def setup():
    state=account.initial(at('09:00'));state['rules'].update(version=dynamic.VERSION,effective_at=at('09:00').isoformat())
    s=dict(id=701,code='600001',name='测试',strategy=dynamic.STRATEGY,trade_date=DAY,created_at=at('09:30'),evidence=dict(previous_date='2026-11-13',source_frozen_at='2026-11-13T17:20:00+08:00',opening_eligible=False))
    p=dict(minutes=reclaim(),minutes_observed_at=at('11:01').isoformat(),quote=dict(t=DAY+' 11:01:00',p=10.36,yc=10,pc=3.6,v=100,h=10.4,l=10),limits=[dict(t=DAY,h=11,l=9)],sector=dict(allowed=True))
    return state,s,{'600001':p}

def test_opening_weakness_can_recover_at_eleven_with_current_price():
    state,s,p=setup();weak=copy.deepcopy(p);weak['600001'].update(minutes=[bar('09:35',10.2,10.1)],minutes_observed_at=at('09:36').isoformat())
    state,d=account.advance(state,at('09:36'),[DAY],[s],weak,dict(allowed=True))
    assert not state['orders'] and state['gates']['701']['state']=='waiting'
    state,d=account.advance(state,at('11:01'),[DAY],[s],p,dict(allowed=True))
    assert d['buys']==1 and state['orders'][0]['price']==10.36 and state['gates']['701']['setup']=='reclaim'
    assert state['orders'][0]['at']==at('11:01').isoformat()
    again,_=account.advance(state,at('11:02'),[DAY],[s],p,dict(allowed=True))
    assert again['cash']==state['cash'] and len(again['orders'])==1

def test_breakout_and_stale_or_incomplete_bars():
    rows=[bar('10:45',10.1,10.15),bar('10:50',10.15,10.18),bar('10:55',10.18,10.2),bar('11:00',10.2,10.3,v=140)]
    assert dynamic.signal(rows,at('11:01'))['setup']=='breakout'
    assert dynamic.signal(rows,at('10:59'))['state']=='waiting'
    # New semantics: a newer quote no longer vetoes the most recent qualified
    # bucket; the original setup logic still applies on that bucket.
    assert dynamic.signal(rows,at('11:07'))['setup']=='breakout'
    assert dynamic.signal(rows[:2]+rows[3:],at('11:01'))['state']=='waiting'
    assert dynamic.signal(rows,at('11:30'))['state']=='expired'

def test_a_confirmed_setup_expires_on_a_new_weak_bar():
    rows=reclaim();assert dynamic.signal(rows,at('11:01'))['state']=='confirmed'
    rows.append(bar('11:05',10.35,10.2))
    assert dynamic.signal(rows,at('11:06'))['state']=='waiting'

@pytest.mark.parametrize('case',['market','sector','limits','stale','future','chase','limit_up','activation','calendar','afternoon'])
def test_dynamic_does_not_bypass_execution_protections(case):
    state,s,p=setup();packet=p['600001'];now=at('11:01');market=dict(allowed=True);calendar=[DAY]
    if case=='market':market=dict(allowed=False,reason='广度待核验')
    if case=='sector':packet['sector']=dict(allowed=False,reason='热点退潮')
    if case=='limits':packet['limits']=[]
    if case=='stale':packet['quote']['t']=DAY+' 10:50:00'
    if case=='future':packet['minutes_observed_at']=at('11:02').isoformat()
    if case=='chase':packet['quote']['p']=10.6
    if case=='limit_up':packet['quote']['p']=11
    if case=='activation':state['rules']['effective_at']=at('11:02').isoformat()
    if case=='calendar':calendar=[]
    if case=='afternoon':now=at('13:01')
    after,_=account.advance(state,now,calendar,[s],p,market)
    assert after['cash']==100000 and not after['orders']

def test_sector_requires_fresh_evidence_and_breadth_is_separate():
    ev={k:dict(status='ready',fetched_at=at('10:59'),payload=rows) for k,rows in [('stockpool_limit_up',[{'dm':'600001','hy':'机械'}]),('stockpool_broken_board',[{'dm':'600002','hy':'食品'}])]}
    assert dynamic.sector_gate(ev,'机械',at('11:01'))['allowed']
    assert not dynamic.sector_gate(ev,'食品',at('11:01'))['allowed']
    assert not dynamic.sector_gate(ev,'机械',at('11:11'))['allowed']

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_prospective_activation_and_pool_are_idempotent_without_rewriting_cash():
    try:
        await account.initialize(at('09:00'))
        async with engine.begin() as c:
            await c.execute(text("UPDATE wb_sim_account SET state=jsonb_set(state,'{cash}','99900') WHERE id=1"))
            await c.execute(text("INSERT INTO wb_paper_batches(trade_date,phase,payload,created_at) VALUES('2026-11-13','review',CAST(:p AS JSONB),'2026-11-13 17:20+08')"),{'p':json.dumps({'rows':[{'code':'600001','name':'测试','industry':'机械'}]})})
        await account.enable_dynamic(at('10:30'));await account.enable_dynamic(at('10:31'))
        async with engine.begin() as c:
            await dynamic.ensure_candidates(c,at('10:32'),['2026-11-13',DAY])
            await dynamic.ensure_candidates(c,at('10:33'),['2026-11-13',DAY])
            rows=(await c.execute(text("SELECT created_at,evidence FROM wb_paper_signals WHERE strategy=:s"),{'s':dynamic.STRATEGY})).mappings().all()
        report=await account.report(DAY)
        assert report['cash']==99900 and len(report['rule_history'])==1 and not report['orders']
        assert report['rules']['effective_at']==at('10:30').isoformat()
        assert len(rows)==1 and rows[0]['created_at']==at('10:32') and not rows[0]['evidence']['opening_eligible']
    finally:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_paper_signals WHERE strategy=:s"),{'s':dynamic.STRATEGY})
            await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date='2026-11-13' AND phase='review'"))
            await c.execute(text('DELETE FROM wb_sim_account'))
        await engine.dispose()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
@pytest.mark.parametrize('source',['snapshot','obs'])
async def test_dynamic_runner_refreshes_pool_and_records_real_time_virtual_fill(monkeypatch,source):
    monkeypatch.setenv('GUANMAI_MINUTE_SOURCE',source)
    from app.services import workbench,live_inputs
    now=at('11:01');_,_,packets=setup();packet=packets['600001']
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return now
    monkeypatch.setattr(account,'datetime',Clock)
    quote=packet['quote']
    ev={'basic_trade_calendar':{'payload':['2026-11-13',DAY]},'market_snapshot_all':{'status':'ready','payload':[{**quote,'dm':f'{i:06d}'} for i in range(1100)]},'stockpool_limit_up':{'status':'ready','fetched_at':now,'payload':[{'dm':'600001','hy':'机械'}]},'stockpool_broken_board':{'status':'ready','fetched_at':now,'payload':[{'dm':'600002','hy':'食品'}]}}
    async def evidence(day):return {**ev,'market_snapshot_all':{'status':'error','payload':[]}}
    async def minutes(*args):
        assert source=='obs'
        return packet['minutes']
    async def sets(codes,day,observed):
        assert source=='snapshot' and codes==['600001'] and day==DAY and observed==now
        return {},{'600001':packet['minutes']}
    async def local_native(codes,day,observed,*,snapshot):
        assert snapshot['600001']==packet['minutes']
        return snapshot
    monkeypatch.setattr(account.minute_bars,'minute_sets',sets)
    monkeypatch.setattr(account.minute_bars,'execution_bars5_many',local_native)
    async def limits(*args):return packet['limits']
    async def call(api,*args,**kwargs):
        assert api=='market_quote_multi'
        return {'ok':True,'data':[{**quote,'dm':'600001'}]}
    monkeypatch.setattr(workbench,'evidence',evidence);monkeypatch.setattr(workbench.liangmai,'call',call)
    monkeypatch.setattr(live_inputs,'morning_minutes',minutes);monkeypatch.setattr(live_inputs,'limits',limits)
    try:
        await account.initialize(at('09:00'));await account.enable_dynamic(at('10:30'))
        async with engine.begin() as c:
            await c.execute(text("INSERT INTO wb_paper_batches(trade_date,phase,payload,created_at) VALUES('2026-11-13','review',CAST(:p AS JSONB),'2026-11-13 17:20+08')"),{'p':json.dumps({'rows':[{'code':'600001','name':'测试','industry':'机械'}]})})
        # Simulate a background refresh while the runner's initial evidence was stale.
        await workbench.save_evidence('market_snapshot_all',DAY,{'ok':True,'data':ev['market_snapshot_all']['payload']})
        await account.run(now);await account.run(now)
        report=await account.report(DAY)
        assert len(report['orders'])==1 and report['orders'][0]['at']==now.isoformat()
        assert report['orders'][0]['price']==10.36 and report['days'][0]['buys']==1
    finally:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_paper_signals WHERE strategy=:s"),{'s':dynamic.STRATEGY})
            await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date='2026-11-13' AND phase='review'"))
            for table in ('wb_evidence','wb_evidence_history'):
                await c.execute(text('DELETE FROM '+table+" WHERE api='market_snapshot_all' AND trade_date=:d"),{'d':DAY})
            for table in ('wb_sim_audit','wb_sim_days','wb_sim_account'):await c.execute(text('DELETE FROM '+table))
        await engine.dispose()

def test_new_intraday_candidate_only_buys_after_a_post_registration_bar():
    from app.services.intraday_discovery import MODEL
    state,s,p=setup()
    for registered,market,expected in [('10:56',True,0),('10:50',False,0),('10:50',True,1)]:
        s['created_at']=at(registered)
        s['evidence']=dict(origin=MODEL,version=MODEL,observed_at=at(registered).isoformat())
        after,d=account.advance(state,at('11:01'),[DAY],[s],p,dict(allowed=market,reason='市场待核验'))
        assert d['buys']==expected
        if expected:
            assert after['orders'][0]['evidence']['selection']==MODEL
            assert after['orders'][0]['at']==at('11:01').isoformat()


def test_new_candidates_require_fresh_quotes_and_industry_and_daily_capacity():
    from app.services.intraday_discovery import select,MODEL
    now=at('10:30');codes=[f'60000{i}' for i in range(9)]
    def item(rows):return dict(payload=rows,status='ready',fetched_at=now)
    ev={'market_snapshot_all':item([dict(dm=c,p=10,v=1,cje=2e8,pc=3,t=now.isoformat()) for c in codes]),
        'stockpool_strong':item([dict(dm=c,mc=c,ztp=11,hy=str(i//3)) for i,c in enumerate(codes)]),
        'basic_stock_list':item([dict(dm=c,mc=c) for c in codes]),
        'stockpool_limit_up':item([dict(dm=str(i),hy=str(i)) for i in range(3)])}
    prior=[dict(code=codes[0],evidence={'origin':'prospective'})]
    picks=select(ev,now,prior)
    assert len(picks)==6 and all(r['code']!=codes[0] for r in picks)
    assert not select(ev,now,prior+[dict(code=r['code'],evidence=dict(row=r,origin=MODEL)) for r in picks])
    ev['market_snapshot_all']['status']='local'
    assert select(ev,now,prior)==picks
    ev['market_snapshot_all']['fetched_at']=at('10:27')
    assert not select(ev,now,prior)
    ev['market_snapshot_all']['fetched_at']=now
    ev['stockpool_limit_up']['status']='local'
    assert not select(ev,now,prior)
    ev['stockpool_limit_up']['status']='ready'
    ev['market_snapshot_all']['payload'][1]['t']=at('10:27').isoformat()
    assert codes[1] not in [r['code'] for r in select(ev,now,prior)]


def staged_holding():
    state,signal,packets = setup()
    state['rules']['management'] = dict(version=account.MANAGEMENT_VERSION,
        effective_at=at('09:30').isoformat(),tranche_weight=.10)
    state['positions'] = [dict(id='690',signal_id=690,code=signal['code'],name=signal['name'],
        buy_day='2026-11-13',bought_at='2026-11-13T10:00:00+08:00',price=10,shares=900,
        cost=9014.09,mark=10,mark_at='2026-11-13T15:00:00+08:00',high_water=10)]
    state['cash'] -= 9014.09
    return state,signal,packets


def test_add_requires_profitable_prior_holding_and_independent_signal_and_verified_buy_limit():
    allowed={'allowed':True}
    cal=['2026-11-13',DAY]
    state,signal,packets=staged_holding()
    for fail in ('sector','market','limits','losing','valuation','fully_invested','exit_only'):
        original=copy.deepcopy(state); inputs=copy.deepcopy(packets); packet=inputs[signal['code']]
        if fail=='sector':packet['sector']['allowed']=False;packet['sector']['reason']='板块不足'
        if fail=='limits':packet['limits']=[]
        if fail=='losing':original['positions'][0]['cost']=9400
        if fail=='valuation':original['positions'][0]['valuation_blocked']='复权待核'
        if fail=='fully_invested':
            original['positions'][0].update(shares=2000,cost=20014)
            original['cash']=79986
        if fail=='exit_only':packet['limits'][0]['exit_only']=True
        state2,_=account.advance(original,at('11:01'),cal,[signal],inputs,
            {'allowed':False,'reason':'市场不足'} if fail=='market' else allowed)
        assert not state2['orders'],fail
    state,_=account.advance(state,at('11:01'),cal,[signal],packets,allowed)
    o=state['orders'][-1];p=state['positions'][0]
    assert len(state['positions'])==1 and o['action']=='add' and o['position_id']=='690'
    assert o['shares']==900 and p['shares']==1800 and account.sellable_shares(p,DAY)==900
    assert p['cost']==pytest.approx(9014.09+o['shares']*o['price']+o['fees'])
    assert p['mark']*p['shares']<=100000*.20
    state,_=account.advance(state,at('11:01'),cal,[signal],packets,allowed)
    assert len(state['orders'])==1
    packet=packets[signal['code']];packet['quote'].update(p=9.5,l=9.49,t=DAY+' 11:02:00')
    state,_=account.advance(state,at('11:02'),cal,[],packets,allowed)
    sale=state['orders'][-1];p=state['positions'][0]
    assert sale['action']=='reduce' and sale['shares']==900 and not p.get('closed_at')
    assert account.sellable_shares(p,DAY)==0 and account.sellable_shares(p,'2026-11-17')==900
    assert round(state['cash']+p['shares']*p['mark']-100000,2)==round(sale['pnl']+p['mark']*p['shares']-p['cost'],2)


def test_partial_profit_sale_only_once_and_campaign_pnl_reconciles_at_final_exit():
    state,signal,packets=staged_holding()
    inputs=packets[signal['code']]
    inputs['quote'].update(p=10.90,h=10.95,pc=9)
    cal=['2026-11-13',DAY]
    state,_=account.advance(state,at('11:01'),cal,[],packets,{'allowed':True})
    assert len(state['orders'])==1 and state['orders'][0]['action']=='reduce'
    assert state['orders'][0]['shares']==400 and state['positions'][0]['shares']==500
    state,_=account.advance(state,at('11:02'),cal,[],packets,{'allowed':True})
    assert len(state['orders'])==1
    inputs['quote'].update(p=10.4,pc=4,t=DAY+' 11:03:00')
    state,daily=account.advance(state,at('11:03'),cal,[],packets,{'allowed':True})
    assert [o['action'] for o in state['orders']]==['reduce','close']
    realized=round(sum(o['pnl'] for o in state['orders']),2)
    assert daily['realized_pnl']==realized
    assert state['positions'][0]['pnl']==realized and state['cash']==round(100000+realized,2)


def test_new_discovery_reserves_room_for_next_session():
    from app.services.intraday_discovery import MODEL
    state,signal,packets=staged_holding()
    state.update(positions=[],cash=100000)
    signal['created_at']=at('10:50')
    signal['evidence']=dict(origin=MODEL,version=MODEL,observed_at=at('10:50').isoformat())
    state,_=account.advance(state,at('11:01'),[DAY],[signal],packets,{'allowed':True})
    assert state['orders'][0]['action']=='open'
    assert 9000<=state['positions'][0]['cost']<=10000


@pytest.mark.parametrize('high,low', [(None,10), (10.4,None), (10.4,0), (9,11), (10.3,10), (11,10.5)])
def test_unverified_intraday_range_blocks_new_buy_but_can_retry(high,low):
    state,signal,packets=setup()
    quote=packets[signal['code']]['quote']
    quote.update(h=high,l=low)
    unchanged,record=account.advance(state,at('11:01'),[DAY],[signal],packets,dict(allowed=True))
    assert unchanged['orders']==[] and unchanged['cash']==state['cash']
    assert record['decisions'][-1]['reason']=='当日高低价缺失或与报价不符，等待有效行情'
    from app.services.execution_audit import summarize
    assert summarize([record])[0]['data_block_checks']==1
    quote.update(h=10.4,l=10)
    healthy,_=account.advance(unchanged,at('11:02'),[DAY],[signal],packets,dict(allowed=True))
    assert len(healthy['orders'])==1
