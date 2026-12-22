import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import text

from app.database import engine
from app.liangmai.snapshot_circuit import market_sample, market_stamp
from app.services import feed_cadence as cadence, market_feed, market_minute_store as minutes, workbench
from app.services.data_evidence import SH


BASE = datetime(2025, 2, 10, 9, 30, tzinfo=SH)
DAY = BASE.date()


def packet(stamp, n, price=10):
    return [dict(dm=f'{600000+i:06d}', t=stamp.isoformat(), pc=1, p=price, yc=9.9, v=30, cje=300)
            for i in range(n)]


def test_quorum_requires_distinct_codes_and_source_timestamps():
    first, second = BASE, BASE + timedelta(seconds=20)
    sparse = packet(first, 999) + packet(second, 1) * 20
    assert cadence.packet_samples(sparse, second)[:2] == (None, 999)
    stamp, count, points = cadence.packet_samples(sparse + packet(first, 1000)[-1:], second, True)
    assert (stamp, count, len(points)) == (first, 1000, 1001)


def test_reopening_watermark_and_minutes_require_a_real_in_session_quorum():
    observed=BASE.replace(hour=13,minute=0,second=10)
    recess=observed.replace(hour=12,minute=59,second=40)
    live=observed.replace(second=3)
    for n,expected in [(0,None),(5,None),(999,None),(1000,live)]:
        raw=packet(recess,5580)+packet(live,n)
        sample=market_sample(raw,observed,with_points=True)
        assert (sample.watermark,sample.valid_codes,sample.outside_codes)==(expected,n,5580)
        assert market_stamp(raw,observed)==expected
        assert {stamp for _,stamp in sample.points}==({live} if n else set())
        candles=minutes.snapshot_rows(DAY,raw,observed)
        assert len(candles)==n
        assert all(row['source_at']==live.isoformat() for row in candles)


def test_identical_receipt_within_window_uses_baseline_and_excludes_local_skips():
    def row(i, age, source, **kw):
        return dict(dict(id=i, at=BASE+timedelta(seconds=age), origin='receipt',
                         source_at=BASE+timedelta(seconds=source) if source is not None else None,
                         qualified_codes=1001, status='ready'), **kw)
    begin, end = BASE+timedelta(minutes=1), BASE+timedelta(minutes=20)
    records = [row(1, 0, 0), row(2, 60, 0), row(3, 120, 120),
               row(4, 180, None, status='error', remote_calls=0), row(5, 240, 240),
               row(6, 600, None, status='error', remote_calls=1)]
    result = cadence.summarize(DAY, begin, end, records)
    assert (result['source_updates'], result['average_interval_seconds'], result['max_interval_seconds']) == (2,120,120)
    assert (result['received'],result['local_skips'],result['repeated_batches'],result['failed_batches']) == (4,1,1,1)
    assert [b['updates'] for b in result['bins']] == [2,0]
    assert result['granularity']['confirmed'] is False
    assert cadence.window(now=end)[1:] == (end-timedelta(minutes=60),end)


@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB') != '1',reason='requires isolated PostgreSQL')
async def test_durable_receipts_do_not_change_true_quotes_and_replay_is_idempotent(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path))
    n = 5587
    record = {'stocks': n, 'synthetic_packets': True, 'header_including_raw_save_ms':[], 'worker_ms':[]}

    async def save(observed, source, price, *, failed=False,invalid=False):
        raw = packet(source,n,price)
        if invalid:
            raw[0]['p']=0
            raw[1]['v']=0
            raw[2]['pc']=None
        result = dict(ok=not failed, _meta=dict(remoteCalls=1, providerAttemptedAt=observed.isoformat(),
                         fetchedAt=observed.isoformat(),sampleCodes=n-3 if invalid else n,sampleWatermark=source.isoformat()))
        if failed: result.update(code='source_regressed',_snapshot_audit=raw)
        else: result['data']=raw
        start=perf_counter()
        saved=await workbench.save_evidence('market_snapshot_all',DAY.isoformat(),result)
        record['header_including_raw_save_ms'].append(round((perf_counter()-start)*1000,1))
        return saved, result

    async def q(sql, **kwargs):
        async with engine.connect() as conn:
            return (await conn.execute(text(sql),kwargs)).all()

    async def drain(saved,at):
        start=perf_counter()
        changed=await minutes.write_snapshot(DAY,None,at,saved['receipt_id'])
        record['worker_ms'].append(round((perf_counter()-start)*1000,1))
        return changed

    try:
        size_query="SELECT pg_total_relation_size('wb_feed_observation')"
        original_size=(await q(size_query))[0][0]
        source=BASE+timedelta(seconds=5)
        first=BASE+timedelta(seconds=10)
        current=BASE+timedelta(seconds=30)
        newer=BASE+timedelta(seconds=35)
        later=BASE+timedelta(minutes=1,seconds=5)
        a,raw=await save(first,source,10)
        aid=a['receipt_id']
        assert await q("SELECT count(*) FROM wb_feed_observation WHERE evidence_id=:id",id=aid)==[(0,)]
        assert await drain(a,first)==n
        replayed=await workbench.save_evidence('market_snapshot_all',DAY.isoformat(),raw)
        assert replayed['duplicate_receipt'] and replayed['receipt_id']==aid
        b,_=await save(current,source,1000,invalid=True)
        assert await drain(b,current)==0
        assert await q("""SELECT quality, count(*) FROM wb_feed_observation
            WHERE evidence_id=:id GROUP BY quality ORDER BY quality""",id=b['receipt_id'])==[('invalid',3),('repeat',n-3)]
        c,_=await save(newer,newer,11)
        assert await drain(c,newer)==n
        d,_=await save(later,source,900,failed=True)
        assert await drain(d,later)==0
        assert await minutes.replay_receipt(DAY,b['receipt_id'])==0
        receipts=await q("""SELECT quality,repeat_count,split_part(batch_id,':',1) FROM wb_feed_receipt
                             WHERE trade_date=:day ORDER BY observed_at""",day=DAY)
        assert receipts==[('ok',0,'batch'),('repeat',n-3,'repeated'),('ok',0,'batch'),('repeat',n,'repeated')]
        assert await q("""SELECT quality,minute,count(*),min(split_part(batch_id,':',1))
            FROM wb_feed_observation WHERE evidence_id=:id GROUP BY quality,minute""",id=d['receipt_id'])==[
                ('repeat',BASE,n,'repeated')]
        assert await q("""SELECT min(open),max(high),min(low),max(price),count(*),max(observed_at)
                          FROM wb_market_minute WHERE trade_date=:day""",day=DAY)==[(10,11,10,11,n,newer)]
        report=await cadence.report(DAY,'09:30','11:30',now=BASE.replace(hour=12))
        assert (report['source_updates'],report['repeated_batches'],report['failed_batches'],report['logged_repeats'])==(2,2,0,n*2-3)
        assert report['average_interval_seconds']==30
        latest=await market_feed.retained(DAY.isoformat())
        assert (latest['stale'],latest['fresh_n'],latest['source_at']) == (True,0,newer.isoformat())
        next_day=(DAY+timedelta(days=1)).isoformat()
        previous=await market_feed.retained(next_day)
        assert (previous['stale'],previous['fresh_n'],previous['source_day'],previous['source_at']) == (
            True,0,DAY.isoformat(),newer.isoformat())
        assert previous['fetched_at']==latest['fetched_at']
        assert await q("SELECT count(*) FROM wb_evidence WHERE trade_date=:day",day=next_day)==[(0,)]
        record.update(observation_rows=4*n, disk_growth_bytes=(await q(size_query))[0][0]-original_size)
        if dest:=os.environ.get('GUANMAI_CADENCE_BENCHMARK'):
            Path(dest).write_text(json.dumps(record,indent=2)+'\n')
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB') != '1',reason='requires isolated PostgreSQL')
async def test_malformed_receipt_does_not_block_later_packets(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path))
    at=BASE+timedelta(days=2)
    day=at.date().isoformat()
    async def save(data,observed):
        return await workbench.save_evidence('market_snapshot_all',day,dict(
            ok=True,data=data,_meta=dict(remoteCalls=1,fetchedAt=observed.isoformat(),
                                         providerAttemptedAt=observed.isoformat())))
    try:
        malformed=await save('not a quote array',at)
        next_at=at+timedelta(minutes=1)
        valid=await save(packet(next_at,1000),next_at)
        assert await minutes.write_snapshot(day,None,next_at,valid['receipt_id'])==1000
        async with engine.connect() as conn:
            row=(await conn.execute(text('SELECT quality,repeat_count FROM wb_feed_receipt WHERE evidence_id=:id'),
                                    dict(id=malformed['receipt_id']))).one()
        assert row==('unqualified',0)
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB') != '1',reason='requires isolated PostgreSQL')
async def test_legacy_recess_header_rechecked_against_original_without_rewriting(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path))
    at=(BASE+timedelta(days=3)).replace(hour=13,minute=0,second=9)
    day=at.date().isoformat()
    recess=at.replace(hour=12,minute=59,second=40)
    live=at.replace(second=3)
    raw=packet(recess,1006)+packet(live,6)
    try:
        saved=await workbench.save_evidence('market_snapshot_all',day,dict(ok=True,data=raw,_meta=dict(
            remoteCalls=1,providerAttemptedAt=at.isoformat(),fetchedAt=at.isoformat())))
        args=dict(id=saved['receipt_id'],recess=recess)
        async with engine.begin() as conn:
            await conn.execute(text("""UPDATE wb_feed_receipt SET source_at=:recess,quality='ok',qualified_codes=1006
                WHERE evidence_id=:id"""),args)  # genuine legacy shape in this disposable database
        assert await minutes.write_snapshot(day,None,at,saved['receipt_id'])==6
        for _ in range(2):
            report=await cadence.report(day,'13:00','13:05',now=at+timedelta(minutes=5))
            assert (report['source_updates'],report['unqualified'],report['failed_batches'])==(0,1,0)
            detail,=report['details']
            assert detail['qualified_codes']==6 and detail['source_at'] is None
            assert detail['reason']=='source_outside_session'
            assert detail['original_header']['source_at']==recess.isoformat()
        async with engine.connect() as conn:
            old=(await conn.execute(text('SELECT source_at,quality,qualified_codes FROM wb_feed_receipt WHERE evidence_id=:id'),args)).one()
            assert old==(recess,'ok',1006)
    finally:
        await engine.dispose()
