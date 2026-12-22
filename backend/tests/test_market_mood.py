from app.services.market_mood import summarize


def evidence(rows):return {'status':'ready','payload':rows}


def test_missing_is_not_zero_and_no_false_signal():
    r=summarize({'stockpool_limit_down':{'status':'empty','payload':[]}}, {}, '2026-09-18')
    assert r['limit_down'] is None and r['seal_rate'] is None
    assert r['state']=='待核验' and not r['execution_eligible']


def test_dedup_union_ladder_and_continuation():
    a={'dm':'000001','mc':'A','hy':'银行','lbc':2};b={'dm':'000002','mc':'B','hy':'地产','lbc':1}
    ev={'stockpool_limit_up':evidence([a,a,b]),'stockpool_broken_board':evidence([a,{'dm':'000003'}])}
    prev={'stockpool_limit_up':evidence([a,{'dm':'000004','hy':'银行','lbc':1}])}
    r=summarize(ev,prev,'2026-09-18','2026-09-17')
    assert r['limit_up']==2 and r['seal_rate']==66.7 and r['overlap']==1
    assert r['consecutive']==1 and r['height']==2
    assert r['continuation']==1 and r['continuation_rate']==50
    assert {s['name']:s['delta'] for s in r['sectors']}=={'银行':-1,'地产':1}


def test_stale_quotes_and_emotion_excluded_and_zero_kept():
    ev={'market_snapshot_all':evidence([{'dm':'000001','t':'2026-09-17','pc':9,'p':1},{'dm':'900001','t':'2026-09-18','pc':9,'p':1},{'dm':'000002','t':'2026-09-18','pc':0,'p':1}]),
        'anomaly_emotion_cycle':evidence([{'date1':20260917,'dmqx':100}])}
    r=summarize(ev,{},'2026-09-18')
    assert r['sample']==1 and r['breadth']==0 and r['vendor'] is None
    ev['anomaly_emotion_cycle']=evidence([{'date1':20260918,'dmqx':0}])
    assert summarize(ev,{},'2026-09-18')['vendor']['dmqx']==0


def test_vendor_report_does_not_override_pool_counts():
    ev={'stockpool_limit_up':evidence([{'dm':'000001','lbc':2}]),
        'anomaly_emotion_cycle':evidence([{'date1':20260918,'ztjs':99,'dtjs':0,'zbjs':27}])}
    r=summarize(ev,{},'2026-09-18')
    assert r['limit_up']==1 and r['limit_down'] is None and r['broken'] is None
    assert r['vendor']['ztjs']==99


def test_promotion_uses_same_stock_and_exact_previous_height():
    ev={'stockpool_limit_up':evidence([{'dm':'000001','lbc':3},{'dm':'000002','lbc':3}])}
    prev={'stockpool_limit_up':evidence([{'dm':'000001','lbc':2},{'dm':'000002','lbc':1},{'dm':'000003','lbc':2}])}
    level=summarize(ev,prev,'2026-09-18')['ladder'][0]
    assert level['count']==2 and level['eligible']==2 and level['promoted']==1


import os
from datetime import datetime
import json
import pytest

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='disposable database only')
async def test_timeline_excludes_after_hours_and_later_backfill(monkeypatch):
    from app.services import workbench
    from app.services.market_mood import report
    from app.database import engine
    from sqlalchemy import text
    from unittest.mock import AsyncMock
    monkeypatch.setattr(workbench,'evidence',AsyncMock(return_value={}))
    day='2024-01-05'
    try:
        async with engine.begin() as c:
            for t in ['2024-01-05T10:00:00+08:00','2024-01-05T16:00:00+08:00','2024-01-06T10:00:00+08:00']:
                await c.execute(text("INSERT INTO wb_evidence_history(api,trade_date,status,payload,row_count,fetched_at) VALUES('stockpool_limit_up',:day,'ready',CAST(:p AS JSONB),1,CAST(:t AS TIMESTAMPTZ))"),{'day':day,'p':json.dumps([{'dm':'000001','lbc':2}]),'t':datetime.fromisoformat(t)})
        r=await report(day)
        assert r['timeline']==[{'time':'10:00:00','count':1,'height':2}]
        assert r['execution_eligible'] is False
    finally:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_evidence_history WHERE trade_date=:day"),{'day':day})
        await engine.dispose()


def test_unknown_board_height_does_not_become_first_board_or_zero():
    r=summarize({'stockpool_limit_up':evidence([{'dm':'000001'}])},{},'2026-09-18')
    assert r['height'] is None and r['consecutive'] is None
    assert r['height_missing']==1 and r['ladder']==[]
