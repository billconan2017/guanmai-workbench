"""The collector can share two verified raw pools; it cannot replay future evidence."""
from datetime import datetime, timedelta
from types import SimpleNamespace
import os

import pytest
from sqlalchemy import text

from app.services.data_evidence import SH
from app.services import pool_receipts as pr
from app.services import workbench as wb

DAY = '2026-12-21'
UP, BROKEN = pr.POOL_KEYS
BASE = datetime.fromisoformat(DAY+'T09:34:00').replace(tzinfo=SH)


def packet(start=BASE):
    received = (start + timedelta(seconds=4)).isoformat()
    finished = (start + timedelta(seconds=6)).isoformat()
    rows = {key: ([dict(dm='002045', hy='消费电子', fbt='093009')], received)
            for key in pr.POOL_KEYS}
    receipts = {key: dict(at=received, source='gateway', code=0, remote_calls=1,
                          verified=True, verified_rows=1, raw_rows=1) for key in rows}
    panel = SimpleNamespace(sources=rows, checked_at=finished,
                            body=dict(day=start.date().isoformat(), snapshot_kind='intraday'))
    return panel, dict(attempt_at=start.isoformat(), finished_at=finished, source_receipts=receipts)


def test_verified_sources_only_and_never_borrow_from_future():
    panel, attempt = packet()
    assert not pr.checked_pools(DAY,panel,attempt,BASE+timedelta(seconds=5))
    now = BASE+timedelta(seconds=76)
    actual = pr.checked_pools(DAY,panel,attempt,now)
    assert set(actual) == set(pr.POOL_KEYS)
    assert actual[UP][1] == BASE+timedelta(seconds=4)
    assert not pr.checked_pools(DAY,panel,attempt,BASE+timedelta(minutes=4))
    assert not pr.checked_pools(DAY,panel,attempt,now+timedelta(days=1))
    panel.body['snapshot_kind']='eod'
    assert not pr.checked_pools(DAY,panel,attempt,now)


@pytest.mark.parametrize('patch', [dict(remote_calls=0), dict(source='local'), dict(code=500),
    dict(verified=False), dict(raw_rows=2), dict(at=DAY+'T09:34:02+08:00')])
def test_independent_genuine_transport_required(patch):
    panel, attempt = packet()
    attempt['source_receipts'][BROKEN].update(patch)
    assert set(pr.checked_pools(DAY,panel,attempt,BASE+timedelta(minutes=1))) == {UP}


@pytest.mark.parametrize('bad', [dict(dm=''), dict(date='2026-12-18'),
    dict(tradeDate='20261211'), dict(fbt='093500'),dict(time=DAY+' 09:36:00')])
def test_reject_foreign_date_and_future_rows(bad):
    panel, attempt = packet()
    panel.sources[UP][0][0].update(bad)
    assert UP not in pr.checked_pools(DAY,panel,attempt,BASE+timedelta(minutes=1))


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('FUPAN_TEST_DB')!='1',reason='isolated DB only')
async def test_atomic_idempotence_and_no_clock_reset(monkeypatch):
    from app.database import engine
    # Synthetic weekday in the disposable cluster. No deletion of existing evidence.
    start=BASE.replace(year=2040,month=1,day=3)
    day=start.date().isoformat()
    class Clock(datetime):
        @classmethod
        def now(cls,zone=None):
            return start+timedelta(seconds=10)
    monkeypatch.setattr(pr,'datetime',Clock)
    monkeypatch.setattr(wb,'datetime',Clock)
    panel,attempt=packet(start)
    first=await pr.publish_pools(day,panel,attempt)
    assert len(first)==2
    assert await pr.publish_pools(day,panel,attempt)==[]
    assert await pr.publish_pools(day,*packet(start-timedelta(seconds=20)))==[]
    # The slow direct collector must not override a later, verified panel receipt.
    other = dict(ok=True,data=[dict(dm='600198',hy='通信')])
    await wb.save_evidence(UP,day,{**other,'_meta':{'fetchedAt':start.isoformat()}})
    assert (await wb.evidence(day))[UP]['payload']==panel.sources[UP][0]
    await wb.save_evidence(UP,day,{**other,'_local':True})
    assert (await wb.evidence(day))[UP]['fetched_at']==start+timedelta(seconds=4)
    await wb.save_evidence(UP,day,{**other,'data':[dict(dm='600198',fbt='102010')]})
    assert (await wb.evidence(day))[UP]['fetched_at']==start+timedelta(seconds=4)
    failure=await wb.local_fallback(UP,day,dict(ok=False,code=500))
    assert not failure['ok']
    await wb.save_evidence(UP,day,failure)
    ev=await wb.evidence(day)
    assert ev[UP]['status']=='local' and ev[UP]['payload']==panel.sources[UP][0]
    assert ev[UP]['fetched_at']==start+timedelta(seconds=4)
    async with engine.connect() as conn:
        entries=(await conn.execute(text("SELECT status FROM wb_evidence_history WHERE trade_date=:d AND api=:a ORDER BY id"),dict(d=day,a=UP))).scalars().all()
        assert entries==['ready','ready','empty','empty','error']
