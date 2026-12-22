"""The multi-day revision fingerprint must bind DATE columns with date objects.

asyncpg rejects ISO strings for DATE parameters ('str' object has no attribute
'toordinal'); a string binding made every 1h/4h HTTP read fall back to warming
in production while unit tests with a mocked revision stayed green (2026-12-11).
"""
import asyncio
from datetime import date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.services import period_sources as chain
from app.services.data_evidence import SH
from test_datahub import postgres, install


@pytest.fixture
async def pg_engine(postgres, tmp_path, monkeypatch):
    db = create_async_engine('postgresql+asyncpg:///postgres', connect_args={'host': postgres})
    async with db.begin() as conn:
        await conn.run_sync(install)
        await conn.execute(text("INSERT INTO wb_evidence(api,trade_date,payload,status) VALUES('chart_native_60:000001','2026-12-08','[]','ready')"))
        await conn.execute(text("""INSERT INTO wb_market_minute(trade_date,minute,code,price,source_at,batch_id,
            first_source_at,first_seen_at,observed_at)
            VALUES('2026-12-08','2026-12-08T10:30:00+08:00','000001',10,'2026-12-08T10:30:20+08:00','b1',
            '2026-12-08T10:30:10+08:00','2026-12-08T10:30:20+08:00','2026-12-08T10:30:20+08:00')"""))
    monkeypatch.setattr(chain, 'engine', db)
    monkeypatch.setenv('GUANMAI_CHART_ROOT', str(tmp_path/'chart_bars'))
    monkeypatch.setenv('GUANMAI_PERIOD_JSON_ROOT', str(tmp_path/'period_json'))
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path/'minutes_market'))
    monkeypatch.setenv('GUANMAI_MINUTE_ZIP_ROOT', str(tmp_path/'minute_zip'))
    monkeypatch.setenv('GUANMAI_DAILY_ROOT', str(tmp_path/'warehouse'))
    async def window(day, size):
        return 'open', ['2026-12-07','2026-12-08'], None
    from app.chart_feed import local_minutes
    monkeypatch.setattr(local_minutes, 'window', window)
    try:
        yield db
    finally:
        await db.dispose()


async def test_hour_revision_binds_dates_and_sees_window_writes(pg_engine):
    now = datetime(2026, 12, 8, 11, 0, tzinfo=SH)
    gen = await chain.revision('000001', '2026-12-08', '1h', 'latest', now)
    assert gen[0] == chain.VERSION
    # The evidence stamp and the DATE-column minute stamp both resolve.
    assert gen[3] != 'None' and gen[4] != 'None'
    # A write on an earlier window day must move the fingerprint too.
    async with pg_engine.begin() as conn:
        await conn.execute(text("""INSERT INTO wb_market_minute(trade_date,minute,code,price,source_at,batch_id,
            first_source_at,first_seen_at,observed_at)
            VALUES('2026-12-07','2026-12-07T10:30:00+08:00','000001',10,'2026-12-07T10:30:20+08:00','b2',
            '2026-12-07T10:30:10+08:00','2026-12-07T10:30:20+08:00','2026-12-08T10:45:00+08:00')"""))
    later = await chain.revision('000001', '2026-12-08', '1h', 'latest', now)
    assert later != gen
