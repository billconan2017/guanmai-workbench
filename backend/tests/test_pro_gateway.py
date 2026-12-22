import asyncio
from contextlib import AsyncExitStack
from datetime import datetime
from multiprocessing import get_context

import pytest

from app.liangmai.bucket import GatewaySlots, TokenBucket, daily_history_active, daily_history_window, history_rate


def occupy_background(slot_dir, ready, stop):
    async def run():
        gate = GatewaySlots(slot_dir)
        async with AsyncExitStack() as slots:
            for _ in range(5):
                await slots.enter_async_context(gate.take(False))
            ready.set()
            await asyncio.to_thread(stop.wait, 8)
    asyncio.run(run())


async def test_five_wire_slots_and_foreground_reserve_across_processes(tmp_path):
    ctx = get_context('spawn')
    ready, stop = ctx.Event(), ctx.Event()
    child = ctx.Process(target=occupy_background, args=(tmp_path, ready, stop))
    child.start()
    try:
        assert await asyncio.to_thread(ready.wait, 4)
        other = GatewaySlots(tmp_path)
        async with asyncio.timeout(1):
            async with other.take(True):
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(.15):
                        async with other.take(False):
                            pytest.fail('background admitted while all five slots are occupied')
    finally:
        stop.set()
        await asyncio.to_thread(child.join, 5)
    assert child.exitcode == 0
    async with asyncio.timeout(1):
        async with other.take(False):
            pass


def test_global_and_history_token_schedules_are_shared(tmp_path):
    now = [0]
    a, b = (TokenBucket(tmp_path/'bucket.sqlite', lambda: now[0]) for _ in range(2))
    assert a.update(1/3, history_interval=1)[0] == 'granted'
    now[0] = .34
    assert b.update(1/3, history_interval=1)[0] == 'wait'
    with a.waiting(True):
        assert b.update(1/3)[0] == 'wait'
        assert a.update(1/3, interactive=True)[0] == 'granted'
    now[0] = 1.01
    assert b.update(1/3, history_interval=1)[0] == 'granted'
    assert a.update(1/3)[0] == 'wait'
    b.update(0, pause=180)
    assert a.update(1/3)[0] == 'cooldown'


def test_session_budgets_and_daily_priority(tmp_path, monkeypatch):
    monkeypatch.setenv('GUANMAI_STATE', str(tmp_path))
    assert not daily_history_active()
    with daily_history_window():
        assert daily_history_active()
    assert not daily_history_active()
    assert [history_rate(datetime(2026,12,11,h,m)) for h,m in [(9,30),(15,35),(18,45),(23,0)]] == [60,140,150,150]
