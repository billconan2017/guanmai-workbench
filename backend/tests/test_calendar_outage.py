"""Same-day exchange proof survives a failed refresh without guessing or replaying trades."""
from datetime import datetime, timedelta
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text
from app.services import workbench, market_session as session
from app.services.data_evidence import SH


@pytest.mark.parametrize('payload',[None,{},['20250102'],'20261221',[]])
async def test_bad_calendar_never_opens_a_weekday(payload,monkeypatch):
    c=MagicMock()
    c.scalar=AsyncMock(return_value=None)
    monkeypatch.setattr(session.engine.__class__,'connect',lambda self:conn)
    conn=MagicMock()
    conn.__aenter__=AsyncMock(return_value=c)
    at=datetime(2026,12,21,14,42,56,tzinfo=SH)
    assert await session.session_calendar(dict(status='error',payload=payload),at)==[]
    assert not session.calendar_dates(payload,'2026-12-21')
    assert c.scalar.await_args.args[1]==dict(day='2026-12-21',at=at)


@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB')!='1',reason='disposable PG only')
async def test_failed_calendar_preserves_last_receipt_and_error_audit():
    api='basic_trade_calendar'
    day='2041-10-02'
    # Deliberately omit a weekday. Neither the fallback nor a timeout may open it.
    dates=['20410930','20411008']
    async def current():
        async with session.engine.connect() as c:
            return (await c.execute(text("""SELECT fetched_at,status,payload FROM wb_evidence
                WHERE trade_date=:day AND api=:api"""),dict(day=day,api=api))).mappings().one()
    try:
        await workbench.save_evidence(api,day,dict(ok=True,data=dates))
        first=await current()
        for _ in range(3):
            await workbench.save_evidence(api,day,dict(ok=False,data=None,code='deadline_exceeded'))
        after=await current()
        assert after['status']=='local' and after['payload']==dates
        assert after['fetched_at']==first['fetched_at']
        async with session.engine.connect() as c:
            assert await c.scalar(text("""SELECT count(*) FROM wb_evidence_history
                WHERE trade_date=:day AND api=:api AND status='error'"""),dict(day=day,api=api))==3
        at=datetime(2041,10,2,14,42,56,tzinfo=SH)
        for item in (after,dict(payload=None,status='error')):
            saved=await session.session_calendar(item,at)
            assert session.session_state(day,saved)['state']=='closed'
        assert not await session.session_calendar(None,at+timedelta(days=1))
    finally:
        async with session.engine.begin() as c:
            for t in ('wb_evidence','wb_evidence_history'):
                await c.execute(text(f'DELETE FROM {t} WHERE trade_date=:day AND api=:api'),dict(day=day,api=api))
