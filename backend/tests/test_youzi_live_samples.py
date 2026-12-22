"""Youzi snapshot projection is a collector-only, strictly timed live fallback."""
from datetime import datetime, timedelta
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from app.chart_feed import collector, snapshot_curve
from app.services import market_minute_store as store
from app.services.data_evidence import SH
from app.youzi import service

AT = datetime(2026, 12, 21, 13, 0, 54, tzinfo=SH)
DAY = AT.date()


def tick(at=AT, **kwargs):
    item = dict(dm='000001', src='youzi', t=(at-timedelta(seconds=25)).isoformat(),
                p=11.77, pc=.6, v=958149, amt=1129858746.55,
                yc=11.7, o=11.73, h=11.85, l=11.7)
    return {**item, **kwargs}


def test_yz_input_clock_lots_and_no_daily_range():
    row, = store.youzi_rows(DAY, [tick()], AT, AT)
    assert row['minute'].endswith('13:00:00+08:00')
    assert row['source_at'].endswith('13:00:29+08:00')
    assert row['open']==row['high']==row['low']==row['price']==11.77
    assert row['volume']==958149 and row['amount']==1129858746.55 and row['quality']=='ok'


def test_yz_reject_stale_missing_or_unverified():
    for changes in [dict(t=None),dict(t=(AT+timedelta(seconds=1)).isoformat()),
                    dict(t=(AT-timedelta(days=1)).isoformat()),dict(p='nan'),dict(amt=None),
                    dict(v=95.8149),dict(v=-1),dict(dm='12345'),dict(src='other'),dict(pc=None)]:
        assert store.youzi_rows(DAY, [tick(**changes)], AT, AT)==[]
    same_day = AT+timedelta(minutes=10)
    assert not store.youzi_rows(DAY,[tick()],AT,same_day)
    assert not store.youzi_rows(DAY,[tick()],same_day,same_day)
    assert not store.youzi_rows(DAY,[tick()],AT,AT-timedelta(seconds=1))
    noon = AT.replace(hour=12)
    assert not store.youzi_rows(DAY,[tick(noon)],noon,noon)


async def test_only_one_current_packet_enters_minute_writer(monkeypatch):
    from app.services import market_session
    obj=SimpleNamespace(clock=lambda:AT,_elect=lambda:True,_calendar=AsyncMock(return_value=[]))
    monkeypatch.setattr(market_session,'session_state',lambda *_:dict(state='open'))
    result=dict(status='ready',cached=False,fetched_at=AT.isoformat(),payload=[tick()])
    read=AsyncMock(return_value=result)
    writer=AsyncMock(return_value=1)
    monkeypatch.setattr(service,'realtime_daily_snapshot',read)
    monkeypatch.setattr(store,'write_youzi_snapshot',writer)
    monkeypatch.setattr(snapshot_curve,'refresh',AsyncMock())
    await collector.Collector.youzi_market_snapshot(obj)
    read.assert_awaited_once_with(DAY.isoformat(),refresh=True)
    writer.assert_awaited_once_with(DAY.isoformat(),result['payload'],AT)
    result['cached']=True
    await collector.Collector.youzi_market_snapshot(obj)
    result.update(cached=False,status='empty')
    await collector.Collector.youzi_market_snapshot(obj)
    assert writer.await_count==1
    monkeypatch.setattr(market_session,'session_state',lambda *_:dict(state='closed'))
    await collector.Collector.youzi_market_snapshot(obj)
    assert read.await_count==3


@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB')!='1',reason='requires isolated disposable PostgreSQL')
async def test_yz_gap_only_and_later_native_priority(tmp_path,monkeypatch):
    from app.database import engine
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path))
    now=AT.replace(year=2037)
    day=now.date()
    monkeypatch.setattr(store,'datetime',SimpleNamespace(now=lambda tz:now))
    async def read():
        async with engine.connect() as c:
            rows=await c.execute(text('SELECT code,batch_id,price,quality,source_at,observed_at FROM wb_market_minute WHERE trade_date=:d'),dict(d=day))
            return {r.code:r for r in rows}
    raw=tick(now)
    native=dict(dm='600198',t=(now-timedelta(seconds=30)).isoformat(),p=5,pc=1,v=1000,cje=500000)
    try:
        assert await store.write_snapshot(day,[native],now)==1
        yz=[raw,tick(now,dm='600198')]
        assert await store.write_youzi_snapshot(day,yz,now)==1
        assert await store.write_youzi_snapshot(day,yz,now)==0
        data=await read()
        assert data['600198'].price==5 and data['000001'].batch_id=='yz:130054'
        assert data['000001'].quality=='ok' and data['000001'].observed_at==now
        assert data['000001'].source_at==now-timedelta(seconds=25)
        # Same symbol and previous close, newer exchange timestamp and
        # non-decreasing turnover: do not pin the earlier Liangmai price.
        peer=dict(native,dm='000002',yc=11.7,p=11.74,v=958125,cje=1129835000)
        assert await store.write_snapshot(day,[peer],now)==1
        for invalid in (dict(yc=11.8),dict(amt=1129810000),dict(t=peer['t'])):
            assert await store.write_youzi_snapshot(day,[tick(now,dm='000002',**invalid)],now)==0
        assert await store.write_youzi_snapshot(day,[tick(now,dm='000002')],now)==1
        assert (await read())['000002'].batch_id=='yz:130054'
        assert await store.write_youzi_snapshot(day,[tick(now,dm='000002')],now)==0
        newer=dict(native,dm='000001',t=(now-timedelta(seconds=5)).isoformat())
        assert await store.write_snapshot(day,[dict(newer,p=None)],now)==0
        assert await store.write_snapshot(day,[newer],now)==1
        assert await store.write_youzi_snapshot(day,yz,now)==0
        assert (await read())['000001'].batch_id=='130054'
    finally:
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM wb_market_minute WHERE trade_date=:d'),dict(d=day))
