import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from app.database import engine
from app.services import dynamic_entry, order_ledger, paper_account as account, paper_periods
from app.services.intraday_discovery import MODEL

SH = ZoneInfo("Asia/Shanghai")
DAY = "2026-11-16"


def at(value):
    return datetime.fromisoformat(value).replace(tzinfo=SH)


def old():
    state = account.initial(at("2026-11-12T09:00"))
    state["rules"].update(version=dynamic_entry.VERSION, effective_at=state["started_at"],
                          management=dict(version=account.MANAGEMENT_VERSION,
                                          effective_at=state["started_at"], tranche_weight=.10))
    state.update(last_tick="2026-11-13T15:00:00+08:00", open_day="2026-11-13")
    return state


def single():
    return paper_periods.new_single_period(old(), at("2026-11-15T16:20"))


def test_single_period_boundary_rejects_reset_and_open_inconsistent_balances():
    a=single()
    assert a["rules"]["initial_cash"] == a["cash"] == a["peak_equity"] == 10000
    assert a["rules"]["max_weight"] == a["rules"]["max_exposure"] == 1
    assert a["rules"]["daily_entries"] == a["rules"]["max_positions"] == 1
    assert paper_periods.for_day(a,DAY)[0] is a
    assert paper_periods.for_day(a,"2026-11-13")[0] == old()
    assert a["prior_account"]["rules"]["management"]["tranche_weight"] == .10
    for wrong in (a, dict(old(), cash=500), dict(old(),positions=[
            dict(shares=100, mark=10, cost=1000)]),dict(old(),open_day=DAY)):
        with pytest.raises(ValueError):
            paper_periods.new_single_period(wrong,at(DAY+"T09:00"))


def test_whole_lots_are_fee_inclusive():
    rules=single()["rules"]
    for price in [1.23, 5.22, 9.99, 10, 10.36, 50, 99.5, 99.9, 102]:
        qty=paper_periods.lot_size_for_budget(10000,price,"600002",rules)
        assert qty%100==0 and qty*price+account.costs(qty*price,"buy",rules)<=10000
        assert (qty+100)*price+account.costs((qty+100)*price,"buy",rules)>10000
    assert paper_periods.lot_size_for_budget(10000,51,"688001",rules)==0


def test_first_qualified_only_t1_and_no_future_cash_reset():
    state=single()
    now=at(DAY+"T11:01")
    def bar(hm,o,c,v=100):
        return dict(t=DAY+' '+hm+':00',o=o,c=c,h=max(o,c)+.02,l=min(o,c)-.02,v=v,sf=0)
    bars=[bar('10:45',10.1,10.2),bar('10:50',10.2,10.3),bar('10:55',10.3,10.2),bar('11:00',10.2,10.35,150)]
    orders=[]
    packets={}
    for i in range(3):
        code='60000'+str(i)
        created=at(DAY+'T10:50')
        orders.append(dict(id=i+3,code=code,name='样本',strategy=dynamic_entry.STRATEGY,
                          trade_date=DAY,created_at=created,evidence=dict(origin=MODEL,
                          version=MODEL,observed_at=created.isoformat())))
        packets[code]=dict(minutes=bars,minutes_observed_at=now.isoformat(),
                           quote=dict(t=DAY+' 11:01:00',p=10.36,yc=10,pc=3.6,v=100,h=10.4,l=10),
                           sector=dict(allowed=i!=0),limits=[dict(t=DAY,h=11,l=9)])
    cal=[DAY,'2026-11-17']
    sent,record=account.advance(state,now,cal,orders,packets,dict(allowed=True))
    assert record['buys']==1 and len(sent['orders'])==1
    p=sent['positions'][0]
    assert p['code']=='600001' and p['shares']==900 and sent['cash']>0
    assert account.sellable_shares(p,DAY)==0
    nxt,_=account.advance(sent,at('2026-11-17T09:02'),cal,[],{},dict(allowed=False))
    assert nxt['cash']==sent['cash'] and account.sellable_shares(nxt['positions'][0],'2026-11-17')==900
    assert order_ledger.selfcheck(nxt)['passed']
    assert nxt['prior_account']==old()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB')!='1',reason='disposable PG only')
async def test_archived_fills_count_without_merging_or_resetting_active_cash():
    state=single()
    fill=dict(at="2026-11-13T09:45:00+08:00",code='600001',name='样本',side='buy',
              price=10,shares=100,fees=6.01,position_id='old')
    state['prior_account']['orders']=[fill]
    async with engine.connect() as c:
        tr=await c.begin()
        try:
            await c.execute(text("DELETE FROM order_record WHERE account_id=1"))
            await order_ledger.sync_fills(c,state['prior_account'])
            await order_ledger.sync_fills(c,state)
            a=await order_ledger.ledger_consistency(c,state)
            assert a['consistent'] and a['json_fills']==a['ledger_rows']==1
            assert order_ledger.selfcheck(state)['fills']==0
        finally:
            await tr.rollback()
