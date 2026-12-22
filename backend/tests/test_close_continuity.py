from datetime import datetime,timedelta
import os
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from app.database import engine
from sqlalchemy import text
from app.services import minute_continuity as continuation,market_minute_store
from app.services.data_evidence import SH


async def test_materialized_minutes_do_not_create_source_updates(monkeypatch, tmp_path):
    if os.getenv('FUPAN_TEST_DB')!='1':
        pytest.skip('requires the isolated migrated cluster')
    # 隔离归档根目录：生产仓已归档的历史分区会拒绝 SQL 写入，测试不得碰生产 parquet。
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path/'minutes_market'))
    hub=create_async_engine(engine.url)
    monkeypatch.setattr(continuation,'engine',hub)
    monkeypatch.setattr(market_minute_store,'engine',hub)
    async def sessions():return ['2026-12-10']
    monkeypatch.setattr(continuation,'stored_calendar',sessions)
    try:
        minute=datetime(2026,12,10,9,31,tzinfo=SH)
        def packet(stamp,price):
            return [dict(dm='602555',t=stamp.isoformat(),p=price,pc=1,v=100,cje=1000)]
        await market_minute_store.write_snapshot(minute.date(),packet(minute,10),minute)
        next_minute=minute+timedelta(minutes=1)
        await continuation.materialize(next_minute,next_minute,next_minute)
        async with hub.connect() as conn:
            assert (await conn.execute(text("""SELECT quality,source_at,batch_id FROM wb_market_minute
                          WHERE code='602555' AND minute=:m"""),dict(m=next_minute))).one()==('repeat',minute,'repeat@0932')
        await market_minute_store.write_snapshot(minute.date(),packet(next_minute,11),next_minute)
        async with hub.connect() as conn:
            assert (await conn.execute(text("""SELECT quality,open,low,source_at FROM wb_market_minute
                       WHERE code='602555' AND minute=:m"""),dict(m=next_minute))).one()==('ok',11,11,next_minute)


    finally:
        async with hub.begin() as conn:
            await conn.execute(text("DELETE FROM wb_market_minute WHERE trade_date=DATE '2026-12-10' AND code='602555'"))
        await hub.dispose()


async def test_vip_minutes_split_recess_and_ignore_overreturn():
    from app.liangmai.minute_windows import fetch_minutes
    seen=[]
    async def request(api,params,ttl):
        seen.append(params)
        return {'ok':True,'data':[{'t':'2026-12-10 09:31:00'},{'t':'2026-12-09 15:00:00'}]}
    rows=await fetch_minutes(request,'600198.SH',['2026-12-10'],'20261210150000',60)
    assert [p['st'][-6:] for p in seen]==['093000','103000','130000','140000']
    assert all(p['lt']==60 for p in seen)
    assert rows==[{'t':'2026-12-10 09:31:00'}]
