"""Dated membership, isolated nightly imports and durable unknown-symbol evidence."""
import importlib.util
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from test_datahub import hub,postgres
from app.services import daily_warehouse as daily

path=Path(__file__).resolve().parents[2]/'scripts/backfill_local_history.py'
spec=importlib.util.spec_from_file_location('night_directory_cli',path)
cli=importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


async def test_new_and_delisted_stocks_do_not_abort_or_falsify_history(hub,tmp_path,monkeypatch):
    monkeypatch.setattr(cli,'engine',hub)
    monkeypatch.setattr(daily,'ROOT',tmp_path)
    async def master(day,codes):
        async with hub.begin() as db:
            await db.execute(text("""INSERT INTO wb_evidence(api,trade_date,status,payload)
                VALUES('basic_stock_list',:day,'ready',CAST(:rows AS jsonb))
                ON CONFLICT(api,trade_date) DO UPDATE SET payload=excluded.payload"""),
                dict(day=day,rows=json.dumps([dict(dm=c) for c in codes])))
    await master('2026-09-22',['600198.SH','000555.SZ'])
    await master('2026-11-30',['600198.SH'])
    await master('2026-12-10',['600198.SH','301639.SZ'])
    key=(cli.repair.DAILY,'2026-09-22','2026-11-30','301639')
    first,last,eligible=await cli.window_directory(key[1],key[2])
    assert (first,last,eligible)==('2026-09-22','2026-11-30',{'000555','600198'})
    assert '301639' in await cli.directory('2026-12-10')
    jobs=cli.journal(tmp_path/'progress.sqlite3')
    try:
        await cli.mark_unknown(jobs,key,first,last)
        await cli.mark_unknown(jobs,key,first,last)
        row=jobs.execute('select status,attempts,rows from jobs').fetchone()
        assert tuple(row)==('unknown_symbol',0,0)
        async with hub.connect() as db:
            gap=(await db.execute(text("SELECT key,backfillable,next_retry FROM data_gaps WHERE dataset='basic_stock_list'"))).one()
            assert json.loads(gap.key)==dict(job='directory_check',code='301639',market='SZ',dataset=cli.repair.DAILY,
                                            start=key[1],end=key[2])
            assert gap.backfillable is False and gap.next_retry is None
        seen=[]
        async def fetch(api,params):
            seen.append(params['full_code'])
            return dict(ok=True,data=[dict(t=key[2],o=10,h=12,l=9,c=11,v=100,a=1100)])
        with daily.connect() as wh:
            other=(*key[:3],'600198')
            assert await cli.run_one(jobs,wh,tmp_path,[key[2]],other,fetch)==('complete',1)
            assert await cli.run_one(jobs,wh,tmp_path,[key[2]],other,fetch)==('skipped',0)
            assert seen==['600198.SH']
            await master(key[2],['600198.SH','301639.SZ'])
            assert '301639' in (await cli.window_directory(key[1],key[2]))[2]
            assert await cli.run_one(jobs,wh,tmp_path,[key[2]],key,fetch)==('complete',1)
        async with hub.connect() as db:
            assert await db.scalar(text("SELECT count(*) FROM data_gaps WHERE dataset='basic_stock_list'"))==0
    finally:
        jobs.close()


async def test_night_workers_overlap_and_drain_even_on_failure():
    import asyncio
    active=peak=0
    finished=[]
    async def work(code):
        nonlocal active,peak
        active+=1
        peak=max(peak,active)
        try:
            await asyncio.sleep(.005 if code==0 else .02)
            if code==0:raise ValueError('test failure')
            finished.append(code)
            return 'complete',1
        finally:
            active-=1
    with pytest.raises(ValueError,match='test failure'):
        await cli.run_batch(range(5),work)
    assert peak==5 and active==0 and sorted(finished)==[1,2,3,4]
    with pytest.raises(ValueError,match='group size'):
        await cli.run_batch(range(6),work)
    assert list(await cli.run_batch([4,1,3],work))==[(4,('complete',1)),(1,('complete',1)),(3,('complete',1))]
