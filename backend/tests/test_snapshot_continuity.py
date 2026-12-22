"""One live transport budget. Quotes, fills and clocks stay independent."""
from contextlib import AsyncExitStack
from datetime import datetime,timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncio
import httpx
import pytest

from app.config import Settings
from app.liangmai import client
from app.liangmai.bucket import GatewaySlots
from app.liangmai.sampling_window import (PRIMARY, ALTERNATE, SnapshotPreference,
                                         protect_market_wire, sampling_window)
from app.liangmai.snapshot_circuit import SnapshotCircuit
from app.services import session_watch
from app.services.data_evidence import SH


def at(time):
    return datetime.fromisoformat('2026-12-11T'+time).replace(tzinfo=SH)


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    class Clock(datetime):
        stamp = at('14:01:12')

        @classmethod
        def now(cls, tz=None):
            return cls.stamp.astimezone(tz)
    monkeypatch.setattr(client,'datetime',Clock)
    api = client.LiangmaiClient(Settings(_env_file=None,liangmai_token='isolated-test'))
    api.snapshot_circuit=SnapshotCircuit(tmp_path/'circuit', clock=lambda: Clock.stamp.timestamp())
    api._slot=AsyncMock(return_value=None)
    api._attempt_budget.clock=lambda: Clock.stamp
    expected=[]
    requests=[]
    async def send(req):
        requests.append(req.url.path.split('/')[-1])
        reply=expected.pop(0)
        if isinstance(reply,int):
            return httpx.Response(reply)
        age, count = reply
        t = (Clock.stamp-timedelta(seconds=age)).isoformat()
        return httpx.Response(200,json={'code':0,'data':[
            dict(t=t,dm=str(600000+i),p=9,pc=1,v=1) for i in range(count)]})
    api._http=httpx.AsyncClient(transport=httpx.MockTransport(send))

    async def poll(*answers):
        expected.extend(answers)
        result=await api.call(PRIMARY,deadline=sampling_window(Clock.stamp))
        assert not expected
        Clock.stamp+=timedelta(seconds=20)
        return result
    try:
        yield SimpleNamespace(poll=poll,api=api,requests=requests,clock=Clock)
    finally:
        await api.close()


async def test_verified_standby_skips_slow_first_leg_then_rechecks_primary(rig):
    result=await rig.poll(502,(10,5100))
    assert result['ok'] and result['_meta']['sourceApi']==ALTERNATE
    hops=rig.api.last_snapshot_round['http']
    assert [(h['api'],h['status']) for h in hops]==[(PRIMARY,502),(ALTERNATE,200)]
    assert all(set(h)=={'api','status','mime','bytes','elapsed_ms','retry_after'} for h in hops)
    for _ in range(2):
        result=await rig.poll((9,5100))
        trace=rig.api.last_snapshot_round
        assert result['_meta']['remoteCalls']==1 and trace['queue_ms']>=0
        assert trace['source_api']==trace['first_api']==ALTERNATE
        assert trace['fresh_codes']==5100 and trace['standby_at'] is None
    await rig.poll((10,5100))
    assert rig.requests==[PRIMARY,ALTERNATE,ALTERNATE,ALTERNATE,PRIMARY]


@pytest.mark.parametrize(('payload','error'), [
    ((126,5100),'source_stale'), ((5,999),'source_insufficient'), ((0,0),'empty_snapshot')])
async def test_invalid_http_success_uses_single_good_tape(rig,payload,error):
    result=await rig.poll(payload,(4,5100))
    assert rig.requests==[PRIMARY,ALTERNATE]
    assert result['_meta']['primaryError']==error
    assert result['ok'] and len(result['data'])==5100
    assert result['_meta']['remoteCalls']==2
    assert not rig.api.snapshot_circuit.status()['failures']


async def test_double_502_gets_one_in_round_retry_within_budget(rig,monkeypatch):
    class Room(datetime):
        offset = 40

        @classmethod
        def now(cls,tz=None):
            # Offset behind the stamp leaves standby room; ahead of it does not.
            return (rig.clock.stamp-timedelta(seconds=cls.offset)).astimezone(tz)
    monkeypatch.setattr(client,'datetime',Room)
    result=await rig.poll(502,502,(5,5100))
    assert result['ok'] and result['_meta']['sourceApi']==PRIMARY
    assert result['_meta']['remoteCalls']==3
    assert rig.requests==[PRIMARY,ALTERNATE,PRIMARY]
    assert not rig.api.snapshot_circuit.status()['failures']
    # Without remaining budget the round still ends after the two legs.
    rig.clock.stamp+=timedelta(seconds=40)
    Room.offset=-50
    result=await rig.poll(502,502)
    assert not result['ok'] and result['_meta']['remoteCalls']==2


async def test_reverse_fallback_preserves_limiter_probes_and_market_clock(rig):
    await rig.poll(502,(10,5100))
    # Keep the preferred source's lease, but the next primary needs a new minute.
    rig.clock.stamp += timedelta(seconds=40)
    result=await rig.poll((5,1100),(5,5100))
    assert result['ok'] and rig.requests[-2:]==[ALTERNATE,PRIMARY]
    assert result['_meta']['sourceApi']==PRIMARY
    rig.clock.stamp += timedelta(seconds=40)
    await rig.poll(502,(10,5100))
    limited=await rig.poll(429)
    assert not limited['ok'] and limited['_meta']['remoteCalls']==1
    assert rig.requests[-1]==ALTERNATE and rig.api.snapshot_circuit.status()['failures']==1


async def test_opening_and_half_open_cannot_bypass_original_primary(rig):
    rig.clock.stamp=at('09:40:20')
    await rig.poll(502,(5,5100))
    rig.clock.stamp=at('09:41:20')
    await rig.poll((5,5100))
    assert rig.requests==[PRIMARY,ALTERNATE,PRIMARY]
    rig.clock.stamp=at('10:00:20')
    # A double gateway 502 with failures<2 now spends its in-round retry.
    await rig.poll(502,502,502)
    rig.clock.stamp=at('10:01:20')
    await rig.poll(502,502,502)
    assert (await rig.poll())['_meta']['remoteCalls']==0
    rig.clock.stamp+=timedelta(seconds=180)
    assert (await rig.poll(502))['_meta']['remoteCalls']==1
    assert rig.requests[-1]==PRIMARY


async def test_persistent_outage_probes_backup_inside_original_deadline(rig):
    rig.clock.stamp=at('10:05:20')
    for _ in range(2):
        await rig.poll(502,502,502)
        rig.clock.stamp+=timedelta(seconds=60)
    for _ in range(2):
        rig.clock.stamp+=timedelta(seconds=181)
        result=await rig.poll(502)
        assert rig.requests[-1]==PRIMARY and result['_meta']['remoteCalls']==1
    assert (await rig.poll())['_meta']['remoteCalls']==0
    rig.clock.stamp+=timedelta(seconds=301)
    result=await rig.poll((5,5110))
    assert rig.requests[-1]==ALTERNATE and result['ok']
    assert result['_meta']['sourceApi']==ALTERNATE and result['_meta']['remoteCalls']==1
    assert rig.api.snapshot_circuit.status()['failures']==0
    assert SnapshotPreference().first(at('09:35:00'),6)==PRIMARY
    assert SnapshotPreference().first(at('10:56:00'),6)==ALTERNATE
    assert SnapshotPreference().first(at('10:56:00'),7)==PRIMARY


def test_route_expires_on_stale_sparse_duplicate_or_lunch():
    for ready,received,advance in [(4999,ALTERNATE,True),(5100,ALTERNATE,False),(5100,PRIMARY,True)]:
        chosen=SnapshotPreference()
        chosen.observe(at('10:03:00'),PRIMARY,received,ready,advance)
        assert chosen.first(at('10:03:20'),0)==PRIMARY
    for start,end in [('11:29:58','11:30:01'),('13:45:00','13:47:00')]:
        chosen=SnapshotPreference()
        chosen.observe(at(start),PRIMARY,ALTERNATE,5100,True)
        assert chosen.first(at(end),0)==PRIMARY


async def test_background_and_interactive_load_leave_real_cross_process_slot(tmp_path):
    assert protect_market_wire(at('09:29:00')) and protect_market_wire(at('13:15:00'))
    assert not protect_market_wire(at('11:35:00')) and not protect_market_wire(at('15:00:00'))
    gate=GatewaySlots(tmp_path)
    other=GatewaySlots(tmp_path)
    async with AsyncExitStack() as stack:
        for i in range(5):
            await stack.enter_async_context(gate.take(i==4,reserve=True))
        for contender in (gate,other):
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(.09):
                    async with contender.take(True,reserve=True):
                        pytest.fail('market slot borrowed')
            async with asyncio.timeout(1):
                async with contender.take(True):
                    pass


def test_session_watch_separates_due_minutes_and_exact_roster_from_latest():
    now=at('10:02:01')
    stats=session_watch.coverage_summary(now,{
        at('09:30'): (5000,4999), at('09:31'):(5001,5000), at('10:00'):(5500,5500)})
    assert stats['through']=='09:59' and stats['minutes']==30
    assert stats['minutes_5000']==2 and stats['by_minute_end']==1
    assert len(stats['under_5000'])==28
    assert session_watch.coverage_summary(at('15:03'),{})['minutes']==240
    q=dict(t=now,p=9,v=1,pc=1)
    assert session_watch.recent_codes([dict(q,code='508060'),dict(q,code='600001')],now,{'600001'})==1


async def test_wire_starts_correlated_even_before_db_receipt(rig,tmp_path,monkeypatch):
    import json
    monkeypatch.setenv('GUANMAI_HEALTH_ROOT',str(tmp_path))
    rig.api._record_wire=True
    await rig.poll(502,(5,5100))
    trace=rig.api.last_snapshot_round
    events=[json.loads(line) for line in (tmp_path/'sampling/2026-12-11-wires.jsonl').read_text().splitlines()]
    assert [e['api'] for e in events]==[PRIMARY,ALTERNATE]
    assert {e['started_at'] for e in events}=={trace['started_at']}
    assert events[1]['wire_at']==trace['standby_at']
    assert all(set(e)=={'started_at','api','wire_at'} for e in events)
