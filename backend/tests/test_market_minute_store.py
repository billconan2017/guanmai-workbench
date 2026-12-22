"""Full-market sampled minutes: exchange times, idempotency, safe retention."""
import asyncio
from collections import deque
from datetime import datetime, timedelta
import os

import pytest
from sqlalchemy import text

from app.services import market_minute_archive as archive, market_minute_store as store
from app.services.data_evidence import SH

AT = datetime(2026, 12, 10, 9, 31, 30, tzinfo=SH)
DAY = AT.date()


def quote(at=AT, **changes):
    return dict(dict(dm='600198.SH',t=at.isoformat(),o=7,h=45,l=2,p=10,yc=9.8,
                     pc=2.04,v=26.2,cje=25_000),**changes)


def test_source_minute_sampled_prices_not_daily_range_and_cumulative_counters():
    old = AT - timedelta(seconds=12)
    rows = store.snapshot_rows(DAY,[quote(p=10.3),quote(old,p=10.1),
                                    quote(AT+timedelta(seconds=8),p=10.2,v=27.4)], AT+timedelta(seconds=12))
    assert len(rows)==1
    r = rows[0]
    assert (r['open'],r['low'],r['high'],r['price']) == (10.1,10.1,10.3,10.2)
    assert (r['minute'],r['first_source_at'],r['source_at']) == (
        AT.replace(second=0).isoformat(),old.isoformat(),(AT+timedelta(seconds=8)).isoformat())
    assert (r['volume'],r['amount'],r['quality']) == (27.4,25_000,'ok')


def test_no_redating_prior_session_or_future_and_no_invalid_sample_becoming_fresh():
    items = [quote(AT-timedelta(days=1)),quote(AT+timedelta(seconds=2)),quote(t=None),
             quote(dm='600199',v=0),quote(dm='600200',p=0),quote(dm='600201',pc=None),quote(dm='bad')]
    assert {r['code']:r['quality'] for r in store.snapshot_rows(DAY,items,AT)} == {
        '600199':'invalid','600200':'invalid','600201':'invalid'}
    assert store.snapshot_rows(DAY,[quote(AT.replace(hour=12))],AT.replace(hour=14)) == []
    bad = quote(AT-timedelta(seconds=13),v=0,p=222)
    row, = store.snapshot_rows(DAY,[bad,quote()],AT)
    assert (row['open'],row['high'],row['first_source_at']) == (10,10,AT.isoformat())


def test_calendar_retains_sixty_exchange_days():
    dates=[(DAY-timedelta(days=i)).isoformat() for i in range(100)
           if (DAY-timedelta(days=i)).weekday()<5]
    dates.pop(13)  # independently supplied exchange calendar closed this weekday
    assert archive.retention_cutoff(dates + dates[:4],DAY.isoformat()).isoformat()==dates[59]
    assert archive.retention_cutoff(dates[:30],DAY.isoformat()) is None


async def test_background_enqueue_never_waits_and_records_overflow_and_write_error(monkeypatch):
    entered, resume = asyncio.Event(), asyncio.Event()
    writes, gaps = [], []
    async def fake_write(day,payload,observed):
        entered.set()
        await resume.wait()
        writes.append(payload)
        if payload=='fail':
            raise ValueError('bad sample')
        return 2
    async def record(dataset,key,reason):
        gaps.append((dataset,key,reason))
    monkeypatch.setattr(store,'_queue',deque())
    monkeypatch.setattr(store,'_pending_gaps',{})
    monkeypatch.setattr(store,'_worker',None)
    monkeypatch.setattr(store,'MAX_BATCHES',1)
    monkeypatch.setattr(store,'record_gap',record)
    monkeypatch.setattr(store,'write_snapshot',fake_write)
    store.submit(DAY.isoformat(),'first',AT)
    await asyncio.wait_for(entered.wait(),1)
    store.submit(DAY.isoformat(),'fail',AT+timedelta(minutes=1))
    store.submit(DAY.isoformat(),'overflow',AT+timedelta(minutes=2))
    assert not writes and len(store._queue)==1
    resume.set()
    await store.stop()
    assert writes==['first','fail']
    assert [g[1] for g in gaps]==['2026-12-10/09:33:30','2026-12-10/09:32:30']


def test_archive_conflict_preserves_old_file_and_staged_rows(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    path = tmp_path/'minute.parquet'
    temp = tmp_path/'stage'
    pq.write_table(pa.table({'code':['600198']}), temp)
    path.write_bytes(b'preexisting distinct archive')
    with pytest.raises(RuntimeError,match='conflicting'):
        archive._publish(temp,path,1)
    assert path.read_bytes()==b'preexisting distinct archive'
    path.unlink()
    with pytest.raises(RuntimeError,match='row count'):
        archive._publish(temp,path,2)
    assert not path.exists()
    archive._publish(temp,path,1)
    archive._publish(temp,path,1)  # interruption after publish, before SQL commit
    assert pq.read_table(path).column('code').to_pylist()==['600198']


@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB') != '1',reason='requires isolated disposable PostgreSQL')
async def test_real_sql_upsert_asof_and_archive(tmp_path,monkeypatch):
    """Requires a disposable database with the new migration and no rows on DAY."""
    from app.database import engine
    import pyarrow.parquet as pq
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path))
    async def read():
        async with engine.connect() as conn:
            return (await conn.execute(text(
                'SELECT * FROM wb_market_minute WHERE trade_date=:day ORDER BY code,minute'),
                {'day':DAY})).mappings().all()
    try:
        assert not await read()
        assert await store.write_snapshot(DAY,[quote()],AT)==1
        assert await store.write_snapshot(DAY,[quote()],AT+timedelta(seconds=2))==0
        early = AT-timedelta(seconds=12)
        assert await store.write_snapshot(DAY,[quote(early,p=9.9,v=20)],early)==1
        last = AT+timedelta(seconds=6)
        assert await store.write_snapshot(DAY,[quote(last,p=10.2,v=31)],last)==1
        row, = await read()
        assert (float(row['open']),float(row['high']),float(row['low']),float(row['price']))==(9.9,10.2,9.9,10.2)
        assert (row['observed_at'],row['first_seen_at'],row['source_at'],float(row['volume']))==(last,early,last,31)
        assert await archive.archive_day(DAY)==1
        assert not await read()
        saved, = pq.ParquetFile(archive.archive_path(DAY)).read().to_pylist()
        assert dict(row)==saved
        with pytest.raises(ValueError,match='already archived'):
            await store.write_snapshot(DAY,[quote()],AT)
    finally:
        await engine.dispose()


async def test_raw_source_gap_is_nonrepairable_and_registration_does_not_block(monkeypatch):
    pending, release = asyncio.Event(), asyncio.Event()
    seen=[]
    async def record(dataset,key,reason,**kw):
        pending.set()
        await release.wait()
        seen.append((dataset,key,reason,kw))
    async def holiday():return []
    monkeypatch.setattr(store,'_queue',deque())
    monkeypatch.setattr(store,'_pending_gaps',{})
    monkeypatch.setattr(store,'_worker',None)
    monkeypatch.setattr(store,'record_gap',record)
    monkeypatch.setattr(store,'stored_calendar',holiday)
    store.submit_upstream_gap(AT,'502',calendar_checked=True)
    await asyncio.wait_for(pending.wait(),1)
    assert not seen
    store.submit_upstream_gap(AT+timedelta(minutes=1),'429',calendar_checked=False)
    release.set()
    await store.stop()
    assert len(seen)==1
    dataset,key,reason,options=seen[0]
    assert dataset=='market_snapshot_all' and key=='2026-12-10/09:31:30' and '502' in reason
    assert options=={'backfillable':False,'attempted_at':AT}


@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB') != '1',reason='requires isolated disposable PostgreSQL')
async def test_real_source_gap_and_replayable_write_gap_roundtrip():
    from app.database import engine
    key='unit-test-source-gap'
    try:
        await store.record_gap('market_snapshot_all',key,'HTTP 502',backfillable=False,attempted_at=AT)
        await store.record_gap('market_minute',key,'write failed')
        async with engine.connect() as conn:
            rows=(await conn.execute(text("""SELECT dataset,backfillable,next_retry,first_seen,last_try FROM data_gaps
                            WHERE key=:key ORDER BY dataset"""),{'key':key})).mappings().all()
        local,upstream=rows
        assert local['backfillable'] and local['next_retry']
        assert not upstream['backfillable'] and upstream['next_retry'] is None
        assert upstream['first_seen']==upstream['last_try']==AT
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM data_gaps WHERE key=:key"),{'key':key})
        await engine.dispose()
