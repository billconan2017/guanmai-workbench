from datetime import datetime, timedelta
from decimal import Decimal
import os

import pytest

from app.services import dynamic_entry, minute_bars
from app.services.data_evidence import SH
from app.services.minute_diagnostics import recorded_reason, window_gaps

DAY = '2026-12-10'

def at(hm):
    return datetime.fromisoformat(DAY+'T'+hm).replace(tzinfo=SH)

def observation(hm, price=10, cum=100, **changes):
    minute = at(hm)
    row = {'minute':minute,'source_at':minute+timedelta(seconds=12),'observed_at':minute+timedelta(seconds=18),
           'open':price,'high':price+.02,'low':price-.01,'price':price+.01,
           'volume':Decimal(str(cum)), 'amount':Decimal(str(cum))*100,'quality':'ok'}
    return {**row, **changes}

def sequence(hm, count, **changes):
    start=at(hm)
    return [observation((start+timedelta(minutes=i)).strftime('%H:%M'), price=10+i*.01, cum=110+i, **changes)
            for i in range(count)]


def test_completed_only_daily_limits_lunch_and_volume_counter():
    rows=[observation('09:25'),*sequence('09:30',120),observation('11:30',cum=240),
          *[observation((at('13:00')+timedelta(minutes=i)).strftime('%H:%M'), cum=241+i) for i in range(120)]]
    assert minute_bars.aggregate(rows,DAY,at('09:34:59'))==[]
    first=minute_bars.aggregate(rows,DAY,at('09:36'))[0]
    assert first['t']==DAY+' 09:35:00'
    assert [first[k] for k in ('o','h','l','c')] == pytest.approx([10,10.06,9.99,10.05])
    assert (first['v'],first['amount'],first['quality'],first['missing_minutes'])==(14,1400,'ok',[])
    morning=minute_bars.aggregate(rows,DAY,at('13:04:59'))
    assert len(morning)==24 and morning[-1]['t']==DAY+' 11:30:00'
    full=minute_bars.aggregate(rows,DAY,at('15:00'))
    assert len(full)==48 and full[24]['t']==DAY+' 13:05:00' and full[24]['v']==5
    assert full[-1]['t']==DAY+' 15:00:00'


def test_coverage_and_missing_baseline_dont_create_volume():
    rows = [observation('09:25'),*sequence('09:30',10)]
    missing_one = [r for r in rows if r['minute'] != at('09:37')]
    second = minute_bars.aggregate(missing_one,DAY,at('09:40'))[-1]
    assert (second['missing_minutes'],second['quality'],second['v'])==(['09:37'],'ok',5)
    missing_two = [r for r in missing_one if r['minute'] != at('09:36')]
    bars = minute_bars.aggregate(missing_two,DAY,at('09:40'))
    # round-3 borrow rule: the gappy 09:40 bucket is never counted as volume,
    # but the earlier qualified 09:35 opening bucket is evaluated on the
    # original rules with the borrow instant recorded.
    assert bars[-1]['quality']=='gappy'
    g=dynamic_entry.signal(bars,at('09:40'),True)
    assert g['state']=='confirmed' and g['setup']=='opening' and g['bar']['t']==DAY+' 09:35:00'
    assert g['borrowed_bucket']['latest_bucket']==DAY+' 09:40:00'
    assert g['borrowed_bucket']['missing_minutes']==['09:36','09:37']
    no_baseline = minute_bars.aggregate(sequence('10:20',5),DAY,at('10:25'))[0]
    assert no_baseline['v'] is None and no_baseline['amount'] is None
    assert dynamic_entry.signal([no_baseline],at('10:26'))['issue']=='missing_bars'


def test_asof_guards_do_not_replay_future_revisions_or_session_counter_reset():
    rows = [observation('09:25'),*sequence('09:30',5)]
    rows[2]['observed_at']=at('10:41')
    rows[3]['source_at']=at('10:30')
    rows[4]['volume']=2
    bars=minute_bars.aggregate(rows,DAY,at('09:36'))
    assert bars[0]['missing_minutes']==['09:31','09:32'] and bars[0]['quality']=='gappy'
    assert bars[0]['v'] is None and bars[0]['amount']==1400
    no_morning_close=[observation('11:29'),*sequence('13:00',5)]
    assert minute_bars.aggregate(no_morning_close,DAY,at('13:06'))[-1]['v'] is None


def test_source_switch_and_equivalence_for_completed_signals(monkeypatch):
    monkeypatch.delenv('GUANMAI_MINUTE_SOURCE',raising=False)
    assert minute_bars.configured_source()=='snapshot'
    monkeypatch.setenv('GUANMAI_MINUTE_SOURCE','obs')
    assert minute_bars.configured_source()=='obs'
    monkeypatch.setenv('GUANMAI_MINUTE_SOURCE','bad')
    with pytest.raises(ValueError):minute_bars.configured_source()
    rows=[observation('09:25'),*sequence('09:30',5)]
    bar = minute_bars.aggregate(rows,DAY,at('09:36'))[0]
    assert dynamic_entry.signal([bar],at('09:36'),True)['setup']=='opening'
    assert dynamic_entry.signal([bar],at('13:06'),True)['state']=='expired'
    over = {**bar,'c':10.4,'h':10.4}
    assert dynamic_entry.signal([over],at('09:36'),True)['issue']=='too_fast'


def test_recorded_reasons_keep_unsplittable_legacy_records_unknown():
    old={'reason':'当前5分钟未转强或拉升过急，继续观察','entry_stage':'signal'}
    assert recorded_reason(old,None,at('09:36'))=='unknown'
    bars=[dict(t=DAY+' 09:35:00',o=10,h=11,l=9,c=10.4,v=1)]
    assert recorded_reason(old,{'payload':bars,'status':'ready'},at('09:36'))=='too_fast'
    assert recorded_reason({'state':'risk','reason':'所属板块未共振'},None,at('09:36'))=='verification'


def test_window_gaps_lists_real_missing_minutes_and_skips_unelapsed_buckets():
    # Label 09:35 is the exclusive right edge of [09:30,09:35): the covered
    # start minutes are 09:30..09:34, all elapsed by 09:36.
    assert window_gaps([],at('09:36')) == ['09:30','09:31','09:32','09:33','09:34']
    rows = [observation('09:25'),*sequence('09:30',10)]
    rows = [r for r in rows if r['minute']!=at('09:37')]
    bars = minute_bars.aggregate(rows,DAY,at('09:41'))
    assert window_gaps(bars,at('09:41')) == ['09:37']
    # At 09:35:00 sharp the bucket [09:30,09:35) has just closed: its five
    # sample minutes 09:30..09:34 are all elapsed and claimable. The in-progress
    # minute 09:35 belongs to the 09:40 bucket and is never listed.
    assert window_gaps([],at('09:35')) == ['09:30','09:31','09:32','09:33','09:34']


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated database only')
async def test_bulk_read_matches_single_replay_and_rejects_future_observation():
    from sqlalchemy import text
    from app.database import engine
    from app.services.market_minute_store import write_snapshot
    day = '2025-02-17'
    start = datetime.fromisoformat(day+'T09:25:00+08:00')
    try:
        for dt in [0,*range(5,20)]:
            source = start+timedelta(minutes=dt,seconds=10)
            received = source+timedelta(seconds=7)
            # Raw counters use lots and yuan, with an average of 10 yuan/share.
            rows = [{'dm':code,'t':source.isoformat(),'p':10+dt*.01,'v':100+dt,
                     'pc':1,'yc':9.90,'cje':(100+dt)*100*10} for code in ('600198','002536')]
            await write_snapshot(day,rows,received)
        for hm,expected,n in [('09:36','09:35',1),('09:41','09:40',2),('09:46','09:45',3)]:
            asof = datetime.fromisoformat(day+'T'+hm+':00+08:00')
            both = await minute_bars.bars5_many(['600198','002536'],day,asof)
            one = await minute_bars.bars5('600198',day,asof)
            assert len(one)==n and one[-1]['t']==day+' '+expected+':00'
            assert both['600198']==both['002536']==one
            assert one[-1]['v']==(9 if n==1 else 5) and not one[-1]['missing_minutes']
    finally:
        async with engine.begin() as conn:
            await conn.execute(text('DELETE FROM wb_market_minute WHERE trade_date=:day'),{'day':start.date()})
        await engine.dispose()


async def test_historical_bars_read_same_native_archive_with_asof_and_code_filters(monkeypatch,tmp_path):
    from unittest.mock import AsyncMock, MagicMock
    import pyarrow as pa
    import pyarrow.parquet as pq
    from app.services import market_minute_archive as archive
    from app.services.market_minute_store import snapshot_rows

    day = '2025-02-17'
    start = datetime.fromisoformat(day+'T09:25:00+08:00')
    asof = start+timedelta(minutes=16)
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path))
    rows = []
    for n in [0,*range(5,15)]:
        stamp=start+timedelta(minutes=n,seconds=10)
        seen=stamp+timedelta(seconds=3)
        for code,mult in [('600198',1),('002536',2)]:
            q={'dm':code,'t':stamp.isoformat(),'p':10+mult*n*.01,'pc':1,'yc':10,'v':50+n,'cje':10000+100*n}
            record,=snapshot_rows(start.date(),[q],seen)
            record.update(trade_date=start.date(),first_seen_at=seen,observed_at=seen,batch_id=seen.strftime('%H%M%S'))
            if n==13 and code=='002536':
                record['observed_at']=asof+timedelta(seconds=1)
            for key in ('minute','source_at','first_source_at'):
                record[key]=datetime.fromisoformat(record[key])
            for key in ('open','high','low','price','prev_close','pct','volume','amount'):
                record[key]=Decimal(str(record[key])).quantize(Decimal('.00000001'))
            rows.append(record)
    path=archive.archive_path(start.date())
    path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows,schema=archive.archive_schema()),path)
    result=MagicMock()
    conn=AsyncMock()
    conn.execute.return_value=result
    db=MagicMock()
    db.connect.return_value.__aenter__.return_value=conn
    monkeypatch.setattr(minute_bars,'engine',db)
    from app.services import quote_calibrate
    monkeypatch.setattr(quote_calibrate,'read_minutes',AsyncMock(return_value={}))
    codes=['600198','002536','000001']
    result.mappings.return_value=[r for r in rows if r['observed_at']<=asof]
    local=await minute_bars.bars5_many(codes,day,asof)
    result.mappings.return_value=[]
    archived=await minute_bars.bars5_many(codes,day,asof)
    assert archived==local
    assert (len(archived['600198']),len(archived['002536']),archived['000001'])==(2,2,[])
    assert archived['002536'][-1]['missing_minutes']==['09:38']
    assert await minute_bars.bars5('600198',day,asof)==local['600198']

    path.write_bytes(b'corrupt footer')
    with pytest.raises(minute_bars.MinuteArchiveError, match='归档质量错误'):
        await minute_bars.bars5('600198',day,asof)
    pq.write_table(pa.table({'code':['600198']}),path)
    with pytest.raises(minute_bars.MinuteArchiveError, match='数据集、版本或字段不符'):
        await minute_bars.bars5('600198',day,asof)
    path.unlink()
    assert await minute_bars.bars5('600198',day,asof)==[]
    def unexpected(*args):
        raise AssertionError('live-day SQL miss must not probe the archive')
    monkeypatch.setattr(archive,'archive_path',unexpected)
    live=datetime.now(SH)
    assert await minute_bars.bars5('600198',live.date(),live)==[]
