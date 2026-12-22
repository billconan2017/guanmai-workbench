from copy import deepcopy
from datetime import datetime
from app.services.context_strategy import build, live_check, auction_candidates
from app.services.data_evidence import SH

DAY='2026-10-09'; PREV='2026-10-08'
def at(t):return datetime.fromisoformat(t).replace(tzinfo=SH)
def fixture():
    stamp=DAY+'T17:20:00+08:00'
    def item(rows, t=stamp):return {'status':'ready','fetched_at':t,'payload':rows}
    up=[{'dm':f'600{i:03d}','hy':'测试行业','lbc':1} for i in range(4)]
    ev={'stockpool_limit_up':item(up),'stockpool_broken_board':item([{'dm':'000001'}]),
        'market_snapshot_all':item([{'dm':f'600{i:03d}','p':10,'pc':2,'t':DAY+' 15:00:00'} for i in range(1000)])}
    previous={'stockpool_limit_up':item(up[:2],PREV+'T17:20:00+08:00')}
    rows=[{'code':r['dm'],'name':r['dm'],'industry':'测试行业','price':10,'amount':2e8,'reasons':['涨停池','强势池'],'net_amount':None} for r in up]
    return rows,ev,previous

def test_regime_changes_capacity_and_does_not_mutate_inputs():
    rows,ev,previous=fixture(); original=deepcopy(rows)
    r=build(rows,ev,previous,DAY,PREV,at(DAY+'T18:00:00'))
    assert r['ready'] and r['capacity']==12 and len(r['rows'])==3
    assert rows==original and r['decisions'][-1]['reason']=='同行业最多3只'
    for q in ev['market_snapshot_all']['payload'][:700]:q['pc']=-1
    r=build(rows,ev,previous,DAY,PREV,at(DAY+'T18:00:00'))
    assert r['ready'] and r['regime']=='分歧偏大' and r['rows']==[] and r['capacity']==0

def test_missing_future_and_sector_contraction_cannot_select():
    rows,ev,previous=fixture()
    ev['stockpool_limit_up']['fetched_at']='2026-10-10T17:20:00+08:00'
    r=build(rows,ev,previous,DAY,PREV,at(DAY+'T18:00:00'))
    assert not r['ready'] and not r['rows']
    rows,ev,previous=fixture()
    previous['stockpool_limit_up']['payload'] += [{'dm':f'000{i:03d}','hy':'测试行业','lbc':1} for i in range(5)]
    r=build(rows,ev,previous,DAY,PREV,at(DAY+'T18:00:00'))
    assert not r['rows'] and all('收缩' in d['reason'] for d in r['decisions'])
    r=build(rows,ev,{},DAY,None,at(DAY+'T18:00:00'))
    assert not r['ready'] and r['capacity']==0

def test_no_fake_first_board_or_lhb_required_gate():
    rows,ev,previous=fixture()
    ev['stockpool_limit_up']['payload'][0].pop('lbc')
    rows[1]['net_amount']=-1000
    rows.append({'code':'000010','name':'强势','industry':'测试行业','price':10,'amount':2e8,'reasons':['强势池']})
    r=build(rows,ev,previous,DAY,PREV,at(DAY+'T18:00:00'))
    assert r['decisions'][0]['reason']=='连板高度缺失'
    assert r['decisions'][-1]['reason']=='非当日涨停候选'
    assert any(x['code']=='600001' and x['context_parts']['龙虎榜']==-10 for x in r['rows'])

def test_auction_preserves_eligibility_and_context():
    rows,ev,previous=fixture();c=build(rows,ev,previous,DAY,PREV,at(DAY+'T18:00:00'))
    auction=[{'code':r['code'],'time':'2026-10-12','qczf':5,'qccje':5e7,'qcwtje':1e8} for r in rows]
    auction[0]['qczf']=9
    result=auction_candidates(c,auction,'2026-10-12')
    assert len(result)==2 and all(r['context']['industry']=='测试行业' for r in result)
    assert not auction_candidates(c,auction,'2026-10-13')

def test_live_requires_fresh_source_quotes_and_rechecks_sector():
    rows,ev,previous=fixture();now=at(DAY+'T09:36:00')
    for item in ev.values():item['fetched_at']=now
    assert live_check(ev,DAY,now,'测试行业')['state']=='unknown' # closing prices are future
    for q in ev['market_snapshot_all']['payload']:q['t']=DAY+' 09:35:00'
    assert live_check(ev,DAY,now,'测试行业')['state']=='confirmed'
    assert live_check(ev,DAY,now,'另一行业')['state']=='rejected'
    for q in ev['market_snapshot_all']['payload'][:700]:q['pc']=-1
    assert live_check(ev,DAY,now,'测试行业')['state']=='rejected'
    ev['stockpool_limit_up']['fetched_at']=at(DAY+'T09:20:00')
    assert live_check(ev,DAY,now,'测试行业')['state']=='unknown'

import os
import json
import pytest

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='disposable database only')
async def test_close_archive_excludes_later_backfill_and_future(monkeypatch):
    from app.services.context_strategy import closing_evidence
    from app.database import engine
    from sqlalchemy import text
    day='2024-03-01';now=at(day+'T18:00:00')
    try:
        async with engine.begin() as c:
            for stamp,code in [(day+'T17:20:00','600001'),(day+'T19:20:00','600002'),('2024-03-02T17:20:00','600003')]:
                await c.execute(text("INSERT INTO wb_evidence_history(api,trade_date,status,payload,row_count,fetched_at) VALUES('stockpool_limit_up',:day,'ready',CAST(:p AS JSONB),1,:t)"),{'day':day,'p':json.dumps([{'dm':code}]),'t':at(stamp)})
        result=await closing_evidence({'stockpool_limit_up':{'status':'ready','fetched_at':at('2024-03-02T17:20:00'),'payload':[{'dm':'600003'}]}},day,now)
        assert result['stockpool_limit_up']['payload']==[{'dm':'600001'}]
    finally:
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM wb_evidence_history WHERE trade_date=:day'),{'day':day})
        await engine.dispose()

def test_lhb_net_from_reported_buy_sell_never_sums_duplicate_reasons():
    from app.services.research import preparation_rows
    base={'thsCode':'600001.SH','name':'测试','buyAmount':300,'sellAmount':200}
    ev={'lhb_daily':{'status':'ready','payload':[base,dict(base,reason='另一上榜原因')]}}
    r=preparation_rows(ev)[0]
    assert r['net_amount']==100 and r['dragon_records']==2
    ev['lhb_daily']['payload'][1]['sellAmount']=400
    assert preparation_rows(ev)[0]['net_amount'] is None
    ev['lhb_daily']['payload']=[{'thsCode':'600001.SH','buyAmount':300}]
    assert preparation_rows(ev)[0]['net_amount'] is None

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='disposable database only')
async def test_context_freezes_as_separate_strategy_and_preserves_primary(monkeypatch):
    from app.services import paper_observer as p
    from app.database import engine
    from sqlalchemy import text
    from unittest.mock import AsyncMock
    row={'code':'600001','name':'测试','industry':'测试行业','overlap':2,'amount':2e8,'price':10,'context_score':80}
    context={'version':'context-limit-v1','ready':True,'capacity':6,'rows':[row]}
    prep={'ready_for_decision':True,'rows':[row],'window':{},'sources':[],'context_strategy':context}
    monkeypatch.setattr(p,'preparation',AsyncMock(return_value=prep))
    ev={'basic_trade_calendar':{'payload':['2024-03-04','2024-03-05']},'auction_morning_grab_amount':{'status':'ready','fetched_at':at('2024-03-05T09:26:30'),'payload':[{'code':'600001','time':'2024-03-05','qczf':5,'qccje':5e7,'qcwtje':1e8}]}}
    monkeypatch.setattr(p.wb,'evidence',AsyncMock(return_value=ev))
    try:
        await p.freeze('2024-03-04',at('2024-03-04T17:31:00'))
        async with engine.begin() as c:
            await c.execute(text("UPDATE wb_paper_batches SET created_at='2024-03-04T17:31:00+08:00' WHERE trade_date='2024-03-04'"))
        result=await p.freeze('2024-03-05',at('2024-03-05T09:27:00'))
        assert result['count']==3
        async with engine.connect() as c:
            batch=(await c.execute(text("SELECT payload FROM wb_paper_batches WHERE trade_date='2024-03-05' AND phase='pre'"))).scalar()
            assert batch['primary']=='close_auction_v2'
            signal=(await c.execute(text("SELECT evidence FROM wb_paper_signals WHERE trade_date='2024-03-05' AND strategy='context_limit_v1'"))).scalar()
            assert signal['context_snapshot']==context
            assert signal['policy']['version']=='context-limit-v1'
            assert signal['row']['combined_score']==88
        assert (await p.freeze('2024-03-05',at('2024-03-05T09:28:00')))['state']=='already_frozen'
    finally:
        async with engine.begin() as c:
            for table in ('wb_paper_signals','wb_paper_batches','wb_plans'):
                await c.execute(text(f"DELETE FROM {table} WHERE trade_date IN ('2024-03-04','2024-03-05')"))
        await engine.dispose()
