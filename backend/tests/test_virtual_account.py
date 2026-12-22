from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from app.services.paper_account import initial,advance,market_gate,costs,RULES
from app.services.live_inputs import instrument_limits

def at(s):return datetime.fromisoformat(s).replace(tzinfo=ZoneInfo('Asia/Shanghai'))
def setup():
 now=at('2026-11-16T09:00:00');state=initial(now)
 s=dict(id=100,trade_date='2026-11-16',created_at=at('2026-11-16T09:26:00'),code='000530',name='测试')
 bar=dict(t='2026-11-16 09:35:00',o=10,c=10.1,h=10.2,l=9.9,v=100,sf=0)
 q=dict(t='2026-11-16 09:36:00',p=10.12,yc=10,v=100,h=10.2,l=9.9,pc=1.2)
 packet={'000530':dict(quote=q,minutes=[bar],limits=[dict(t='2026-11-16',h=11,l=9)])}
 return state,s,packet
CAL=['2026-11-16','2026-11-17','2026-11-18','2026-11-19','2026-11-20','2026-11-23']
MKT=dict(allowed=True,reason='通过')

def buy():
 state,s,p=setup();state,_=advance(state,at('2026-11-16T09:36:00'),CAL,[s],p,MKT)
 p['000530']['quote']['t']='2026-11-16 09:40:00'
 state,day=advance(state,at('2026-11-16T09:40:00'),CAL,[s],p,MKT)
 return state,s,p,day

def test_current_quote_cash_lot_costs_and_idempotency():
 state,s,p,day=buy();assert day['buys']==1
 position=state['positions'][0]
 assert position['price']==10.12 and position['shares']%100==0 and position['cost']<=20000
 assert state['cash']+position['cost']==100000
 repeated,_=advance(state,at('2026-11-16T09:41:00'),CAL,[s],p,MKT)
 assert repeated['orders']==state['orders'] and repeated['cash']==state['cash']

def test_t_plus_one_stop_exit_and_overnight_daily_pnl():
 state,s,p,d=buy();q=p['000530']['quote'];q.update(p=9.5,l=9.5,t='2026-11-16 10:00:00',pc=-5)
 state,d=advance(state,at('2026-11-16T10:00:00'),CAL,[],p,MKT)
 assert len(state['orders'])==1 and not state['positions'][0].get('closed_at')
 q.update(t='2026-11-17 09:31:00',p=9.4,l=9.4);p['000530']['limits']=[dict(t='2026-11-17',h=11,l=9)]
 state,d=advance(state,at('2026-11-17T09:31:00'),CAL,[],p,MKT)
 assert state['orders'][-1]['side']=='sell' and state['positions'][0]['pnl']<0 and d['daily_pnl']<0
 assert state['cash']==100000+state['positions'][0]['pnl']

@pytest.mark.parametrize('case',['stale','limit','chase','weak','late_gate','old_signal','not_trade'])
def test_no_fabricated_or_ineligible_entries(case):
 state,s,p=setup();state,_=advance(state,at('2026-11-16T09:36:00'),CAL,[s],p,MKT)
 p['000530']['quote']['t']='2026-11-16 09:40:00';market=MKT;cal=CAL
 if case=='stale':p['000530']['quote']['t']='2026-11-13 09:40:00'
 if case=='limit':p['000530']['limits']=[]
 if case=='chase':p['000530']['quote']['p']=10.5
 if case=='weak':market={'allowed':False,'reason':'弱市'}
 if case=='late_gate':state['gates']={}
 if case=='old_signal':s['created_at']=at('2026-11-16T08:26:00')
 if case=='not_trade':cal=[]
 state,_=advance(state,at('2026-11-16T09:40:00'),cal,[s],p,market)
 assert not state['orders'] and state['cash']==100000

def test_limit_down_preserves_position_and_never_realizes_profit():
 state,s,p,d=buy();p['000530']['quote'].update(t='2026-11-17 09:31:00',p=9,l=9)
 p['000530']['limits']=[dict(t='2026-11-17',l=9,h=11)]
 state,d=advance(state,at('2026-11-17T09:31:00'),CAL,[],p,MKT)
 assert len(state['orders'])==1 and d['positions']==1 and d['decisions'][0]['state']=='blocked'

def test_daily_capacity_and_cross_day_cash_reuse():
 state,s,p=setup();ss=[{**s,'id':100+i,'code':f'{i:06d}'} for i in range(1,5)]
 pp={x['code']:__import__('copy').deepcopy(p['000530']) for x in ss}
 state,_=advance(state,at('2026-11-16T09:36:00'),CAL,ss,pp,MKT)
 for packet in pp.values():packet['quote']['t']='2026-11-16 09:40:00'
 state,d=advance(state,at('2026-11-16T09:40:00'),CAL,ss,pp,MKT)
 assert d['buys']==2 and state['cash']>=60000

def test_instrument_must_match_same_day_fresh_quote_and_previous_close():
 data={'ii':'000530','is':0,'up':11,'dp':9,'pc':10}
 q={'t':'2026-11-16 09:40:00','yc':10}
 assert instrument_limits(data,q,'000530','2026-11-16',at('2026-11-16T09:41:00'))[0]['h']==11
 assert not instrument_limits(data,{**q,'yc':10.3},'000530','2026-11-16',at('2026-11-16T09:41:00'))
 assert not instrument_limits(data,q,'000530','2026-11-17',at('2026-11-17T09:41:00'))
 assert not instrument_limits({**data,'is':1},q,'000530','2026-11-16',at('2026-11-16T09:41:00'))

def test_market_gate_requires_actual_source_times():
 q={'t':'2026-11-16 09:40:00','p':10,'v':100,'pc':1}
 payload=[{**q,'dm':f'{i:06d}'} for i in range(1100)]
 ev={'market_snapshot_all':{'payload':payload}}
 assert market_gate(ev,at('2026-11-16T09:41:00'))['allowed']
 assert not market_gate(ev,at('2026-11-16T09:44:00'))['allowed']

def test_maximum_holding_sells_at_current_quote_not_prior_peak():
 state,s,p,d=buy();pos=state['positions'][0];pos.update(high_water=10.3)
 p['000530']['quote'].update(t='2026-11-23 14:51:00',p=10.2,pc=2)
 p['000530']['limits']=[dict(t='2026-11-23',h=11,l=9)]
 state,d=advance(state,at('2026-11-23T14:51:00'),CAL,[],p,MKT)
 assert d['sells']==1 and state['orders'][-1]['price']==10.2
 assert '5日' in state['orders'][-1]['reason']

import os
from sqlalchemy import text
from app.database import engine
from app.services import paper_account as account

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_database_restart_does_not_reset_cash_and_daily_audit_is_durable():
 try:
  await account.initialize(at('2026-11-16T09:00:00'))
  async with engine.begin() as c:
   await c.execute(text("UPDATE wb_sim_account SET state=jsonb_set(state,'{cash}','99900') WHERE id=1"))
   await c.execute(text("INSERT INTO wb_sim_days(day,payload) VALUES('2026-11-16','{\"day\":\"2026-11-16\",\"status\":\"盘中\"}')"))
   await c.execute(text("INSERT INTO wb_sim_audit(day,payload) VALUES('2026-11-16','{\"asof\":\"2026-11-16T09:40:00+08:00\"}')"))
  await account.initialize(at('2026-11-17T09:00:00'))
  r=await account.report('2026-11-16')
  assert r['cash']==99900 and r['started_at'].startswith('2026-11-16') and len(r['audit'])==1
  async with engine.begin() as c:
   await c.execute(text('DELETE FROM wb_sim_audit'));await c.execute(text('DELETE FROM wb_sim_days'));await c.execute(text('DELETE FROM wb_sim_account'))
 finally:await engine.dispose()

def test_skill_aliases_use_the_same_gateway_contracts():
 from app.liangmai.contracts import prepare
 assert prepare('stock_instrument',{'full_code':'000530'})[0]=='basic_stock_instrument'
 assert prepare('tcalendar_list',{'year':'2026'})[0]=='basic_trade_calendar'

def test_corporate_action_discontinuity_blocks_fabricated_sale_and_valuation():
 state,s,p,d=buy();pos=state['positions'][0];pos.update(mark=10.12,mark_at='2026-11-16 15:00:00')
 p['000530']['quote'].update(t='2026-11-17 09:31:00',p=5,yc=5.06)
 p['000530']['limits']=[dict(t='2026-11-17',l=4.55,h=5.57)]
 state,d=advance(state,at('2026-11-17T09:31:00'),CAL,[],p,MKT)
 assert len(state['orders'])==1 and state['positions'][0]['mark']==10.12 and d['stale_codes']==['000530']

def test_failed_confirmation_stays_rejected_after_entry_window():
 state,s,p=setup();p['000530']['minutes'][0].update(c=9.95)
 state,d=advance(state,at('2026-11-16T09:36:00'),CAL,[s],p,MKT)
 assert d['decisions'][0]['state']=='rejected'
 assert d['decisions'][0]['signal_id']==s['id']
 state,d=advance(state,at('2026-11-16T10:05:00'),CAL,[s],p,MKT)
 assert d['decisions'][0]['state']=='rejected' and '09:35' in d['decisions'][0]['reason']
 assert not state['orders']

def test_last_price_filter_is_not_erased_after_ten():
 state,s,p=setup();state,_=advance(state,at('2026-11-16T09:36:00'),CAL,[s],p,MKT)
 p['000530']['quote'].update(p=10.5,h=10.5,t='2026-11-16 09:59:00')
 state,d=advance(state,at('2026-11-16T09:59:00'),CAL,[s],p,MKT)
 reason=d['decisions'][0]['reason']
 state,d=advance(state,at('2026-11-16T10:01:00'),CAL,[s],p,MKT)
 assert d['decisions'][0]['reason']==reason and d['decisions'][0]['window_closed']
 assert d['decisions'][0]['state']=='filtered' and not state['orders']

def test_vendor_failure_is_distinct_from_a_weak_market():
 gate=market_gate({'market_snapshot_all':{'status':'error','payload':None}},at('2026-11-16T09:40:00'))
 assert not gate['allowed'] and gate['data_issue'] and '获取失败' in gate['reason']

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_opening_confirmation_does_not_wait_for_failed_market_or_limit_apis(monkeypatch):
 """A broad-feed outage must not consume the short opening-bar capture window."""
 import json
 from app.services import workbench,live_inputs
 now=at('2026-11-16T09:36:00');state,s,packets=setup();signal_id=None
 class FixedDatetime(datetime):
  @classmethod
  def now(cls,tz=None):return now
 monkeypatch.setattr(account,'datetime',FixedDatetime)
 async def evidence(day):return {'basic_trade_calendar':{'payload':CAL},'market_snapshot_all':{'status':'error'}}
 async def forbidden(*a,**kw):raise AssertionError('quote, limit and market feeds must not delay gate capture')
 async def minutes(code,day,observed):return packets[code]['minutes']
 monkeypatch.setattr(workbench,'evidence',evidence)
 monkeypatch.setattr(workbench.liangmai,'call',forbidden)
 monkeypatch.setattr(live_inputs,'limits',forbidden)
 monkeypatch.setattr(live_inputs,'minutes',minutes)
 try:
  await account.initialize(at('2026-11-16T09:00:00'))
  async with engine.begin() as c:
   signal_id=(await c.execute(text("INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence,created_at) VALUES(:d,'close_auction_v2',:c,:n,CAST(:e AS JSONB),:at) RETURNING id"),dict(d=s['trade_date'],c=s['code'],n=s['name'],e=json.dumps({'row':{'score':65}}),at=s['created_at']))).scalar()
  await account.run(now)
  r=await account.report('2026-11-16')
  assert r['gates'][str(signal_id)]['state']=='confirmed'
  assert not r['orders'] and r['days'][0]['confirmed']==1
  assert not r['days'][0]['market']['allowed']
 finally:
  async with engine.begin() as c:
   if signal_id:await c.execute(text('DELETE FROM wb_paper_signals WHERE id=:id'),{'id':signal_id})
   await c.execute(text('DELETE FROM wb_sim_audit'));await c.execute(text('DELETE FROM wb_sim_days'));await c.execute(text('DELETE FROM wb_sim_account'))
  await engine.dispose()

def test_timely_observed_bar_survives_slow_held_position_checks():
 state,s,p=setup();p['000530']['minutes_observed_at']='2026-11-16T09:39:00+08:00'
 state,d=advance(state,at('2026-11-16T09:40:10'),CAL,[s],p,{'allowed':False,'reason':'行情待核验'})
 assert state['gates'][str(s['id'])]['at'].startswith('2026-11-16T09:39:00')
 assert d['confirmed']==1 and not state['orders']

def test_future_observation_timestamp_cannot_confirm_or_buy():
 state,s,p=setup();p['000530']['minutes_observed_at']='2026-11-16T09:39:00+08:00'
 state,d=advance(state,at('2026-11-16T09:36:00'),CAL,[s],p,MKT)
 assert not state['gates'] and not state['orders']


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_market_quality_uses_full_selected_day_while_detail_stays_bounded():
    from datetime import timedelta
    import json
    from app.services.execution_audit import session_quality

    day = '2026-11-16'
    def check(ts, **fields):
        return dict(day=day, asof=at(day+'T'+ts).isoformat(), **fields)
    reports = [
        check('09:34:59', market={'data_issue':True}),
        check('09:35:00', market={'data_issue':True}),
        check('09:36:00', market={'allowed':False,'data_issue':False}),
        check('09:40:00', market={'active':False,'data_issue':True}),
        check('09:41:00'), check('09:42:00', market={}), check('09:43:00',market=None),
        check('11:30:00', market={'data_issue':True}),
    ]
    start = at(day+'T13:00:00')
    for sec in range(361):
        reports.append(dict(day=day, asof=(start+timedelta(seconds=sec)).isoformat(),
                            market={'data_issue':sec%30==0}, decisions=[{'index': sec}]))
    reports.append(check('15:00:00', market={'data_issue':True}))
    insert = text('INSERT INTO wb_sim_audit(day,payload) VALUES(:day,CAST(:item AS JSONB))')
    try:
        await account.initialize(at(day+'T09:00:00'))
        async with engine.begin() as c:
            await c.execute(insert,[dict(day=day,item=json.dumps(r)) for r in reports])
            await c.execute(insert,dict(day='2026-11-17',item=json.dumps(check('09:37:00',market={'data_issue':True}))))
        result=await account.report(day)
        assert result['quality_day']==day
        assert result['audit']==list(reversed(reports))[:360]
        assert result['market_quality']==session_quality(reports)
        assert [(r['rounds'],r['insufficient']) for r in result['market_quality']]==[(2,1),(361,13)]
    finally:
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM wb_sim_audit'))
            await c.execute(text('DELETE FROM wb_sim_account'))
        await engine.dispose()
