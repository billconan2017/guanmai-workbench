"""Permission, provenance and as-of boundaries for locally stored execution candles."""
from datetime import datetime,timedelta
import json
import os

import pytest
from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH
from app.services import dynamic_entry, minute_bars as bars


DAY='2025-04-09'
CODE='600198'
def at(clock):
    return datetime.fromisoformat(DAY+'T'+clock).replace(tzinfo=SH)
def raw(clock,price=10):
    return dict(t=DAY+' '+clock+':00',o=price,h=price+.03,l=price-.01,c=price+.02,v=500,sf=0,a=500*100*price)
def native(clock,price=10):
    record={'api':'paper_morning_minute:'+CODE,'bar':raw(clock,price),'evidence_id':1,'fetched_at':at(clock)+timedelta(seconds=3)}
    return bars.native_bar(CODE,record,at(clock).date(),at('11:00'))
def snap(clock,**changes):
    end=at(clock)
    return {**raw(clock),'source':'wb_market_minute','source_at':(end-timedelta(seconds=18)).isoformat(),
            'observed_at':(end-timedelta(seconds=8)).isoformat(),'missing_minutes':[],'quality':'ok',**changes}


def test_same_bucket_only_and_provenance_for_missing_volume_and_known_zero():
    a,b,c,d=[native(t) for t in ('09:35','09:40','09:45','09:50')]
    local=[snap('09:35',v=None),snap('09:40',v=0),snap('09:45',v=220)]
    result=bars.merge_execution_bars(local,{r['t']:r for r in (a,b,c,d)})
    assert [r['source'] for r in result]==[a['source'],'wb_market_minute','wb_market_minute',d['source']]
    assert result[0]['snapshot_volume_missing'] and result[0]['snapshot_quality']=='ok'
    assert result[-1]['snapshot_quality']=='missing'
    assert result[-1]['snapshot_missing_minutes']==['09:45','09:46','09:47','09:48','09:49']
    # round-3 borrow rule: the newer bucket is missing entirely, but the older
    # qualified opening bucket is evaluated on the original rules and the
    # borrow instant is recorded; it is no longer vetoed to missing_bars.
    borrowed=dynamic_entry.signal(result[:1],at('09:40:15'),True)
    assert borrowed['state']=='confirmed' and borrowed['setup']=='opening'
    assert borrowed['borrowed_bucket']['used_bar']==result[0]['t']
    assert borrowed['borrowed_bucket']['boundary_bucket']=='2025-04-09 09:40:00'
    assert borrowed['borrowed_bucket']['missing_minutes']==['09:35','09:36','09:37','09:38','09:39']
    assert '借用09:35桶' in borrowed['reason']
    before=result[0].copy()
    before['observed_at']=at('11:00').isoformat()
    assert dynamic_entry.signal([before],at('09:36'),True)['issue']=='missing_bars'


def test_mixed_raw_volume_never_confirms_a_spurious_breakout():
    local=[snap(hm,v=.01) for hm in ('09:35','09:40','09:45')]
    final=native('09:50',10.1)
    rows=bars.merge_execution_bars(local,{final['t']:final})
    gate=dynamic_entry.signal(rows,at('09:51'))
    assert gate['state']=='waiting' and gate['issue']=='verification'
    official=[native(hm) for hm in ('09:35','09:40','09:45')]+[{**final,'v':700}]
    rows=bars.merge_execution_bars(local,{r['t']:r for r in official})
    gate=dynamic_entry.signal(rows,at('09:51'))
    assert gate['setup']=='breakout' and gate['volume_basis']=='native_5m'
    assert gate['volume_values']==[500,500,500,700]
    assert [i['source'] for i in gate['inputs']]==['wb_market_minute']*3+[final['source']]
    rows[-1]['native_volume']=None
    assert dynamic_entry.signal(rows,at('09:51'))['issue']=='verification'
    rows[-1]['native_volume']=500
    assert dynamic_entry.signal(rows,at('09:51'))['state']=='waiting'


def test_native_guards_require_matching_identity_date_session_receipt_and_suspension():
    day=at('09:35').date()
    envelope=dict(api='intraday_5:'+CODE,fetched_at=at('09:35:10'),bar=raw('09:35'),evidence_id=123)
    assert bars.native_bar(CODE,envelope,day,at('09:35:11'))['native_evidence_id']==123
    for change in [dict(t=DAY+' 09:40:00'),dict(t='2025-04-08 09:35:00'),dict(t=DAY+' 09:34:59'),
                   dict(dm='000555'),dict(h=8),dict(v=0),dict(sf=1),dict(cq='q'),dict(interval='1'),
                   dict(source_api='5分钟合成')]:
        assert bars.native_bar(CODE,{**envelope,'bar':{**envelope['bar'],**change}},day,at('11:00')) is None
    assert bars.native_bar(CODE,envelope,day,at('09:35:09')) is None
    assert bars.native_bar(CODE,{**envelope,'api':'chart_native_5:'+CODE},day,at('11:00')) is None


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_batch_asof_archive_ignores_future_wrong_scope_and_conflict(monkeypatch):
    keys=['paper_morning_minute:'+CODE,'intraday_5:'+CODE,'paper_morning_minute:000555']
    try:
        async with engine.begin() as conn:
            for api,clock,items in [
                (keys[0],'09:40:01',[raw('09:35'),raw('09:40'),raw('09:45')]), # 09:45 has not closed
                (keys[0],'09:43:00',[raw('09:40',10.5)]), # later correction
                (keys[2],'09:40:04',[{**raw('09:40'),'code':CODE}]), # payload identity conflict
                (keys[1],'09:47:00',[raw('09:35',12)]), # second valid source conflicts with first
                (keys[1],'09:50:02',[raw('09:50',10),raw('09:50',11)]), # duplicate conflicting bucket
            ]:
                await conn.execute(text("""INSERT INTO wb_evidence_history(api,trade_date,status,payload,row_count,fetched_at)
                    VALUES (:api,:d,'ready',CAST(:payload AS jsonb),:n,:at)"""),
                    {'api':api,'d':DAY,'payload':json.dumps(items),'n':len(items),'at':at(clock)})
        first=await bars.execution_bars5_many([CODE,'000555'],DAY,at('09:41'),snapshot={})
        assert [b['o'] for b in first[CODE]]==[10,10] and first['000555']==[]
        revised=await bars.execution_bars5_many([CODE],DAY,at('09:46'),snapshot={})
        assert [b['o'] for b in revised[CODE]]==[10,10.5]
        later=await bars.execution_bars5_many([CODE],DAY,at('09:51'),snapshot={})
        assert [b['t'] for b in later[CODE]]==[DAY+' 09:40:00']
        mixed=[snap('09:35',v=710,source='calibrated_1m',volume_basis='native_lots'),
               snap('09:40',v=.01,source='sampled_calibrated_1m',volume_basis='sampled_counter')]
        before=await bars.execution_bars5_many([CODE],DAY,at('09:40:00'),snapshot={CODE:mixed})
        assert 'native_volume' not in before[CODE][-1]
        after=await bars.execution_bars5_many([CODE],DAY,at('09:40:02'),snapshot={CODE:mixed})
        attached=after[CODE][-1]
        assert attached['source']=='sampled_calibrated_1m' and attached['v']==.01
        assert attached['native_volume']==500 and attached['native_volume_source']==keys[0]
        complete=[snap('09:35',v=10),snap('09:40',v=0)]
        def forbidden():
            raise AssertionError('complete snapshot must avoid even local native read')
        monkeypatch.setattr(bars,'engine',type('Never',(),{'connect':staticmethod(forbidden)})())
        results=await bars.execution_bars5_many([CODE],DAY,at('09:41'),snapshot={CODE:complete})
        assert results[CODE][0]['source']=='wb_market_minute' and results[CODE][1]['v']==0
    finally:
        async with engine.begin() as conn:
            await conn.execute(text('DELETE FROM wb_evidence_history WHERE trade_date=:d AND api=ANY(CAST(:apis AS text[]))'),
                               {'d':DAY,'apis':keys})
        await engine.dispose()
