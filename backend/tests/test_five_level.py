import asyncio
from datetime import datetime

import pytest

from app.services import five_level as fl
from app.services.data_evidence import SH

TODAY = datetime.now(SH).date().isoformat()


def _upstream_payload(t='2026-12-17 09:35:00'):
    return {'ok': True, 'data': {'t': t,
                                 'ps': [16.74, 16.75, 16.76, 16.77, 16.79],
                                 'vs': [33, 46, 194, 1, 87],
                                 'pb': [16.73, 16.72, 16.70, 16.68, 16.66],
                                 'vb': [3, 193, 6, 50, 96]}}


@pytest.fixture(autouse=True)
def _clean():
    fl.reset()
    yield
    fl.reset()


def test_fresh_cache_is_served_without_calling_upstream_again(monkeypatch):
    calls = []

    async def fake(code):
        calls.append(code)
        return _upstream_payload()

    monkeypatch.setattr(fl, '_upstream', fake)
    a = asyncio.run(fl.read('605011'))
    b = asyncio.run(fl.read('605011'))
    assert a['status'] == 'ready' and a['stale'] is False and a['age_seconds'] == 0.0
    assert b['status'] == 'ready' and b['stale'] is False
    assert a['levels'][0] == {'level': 1, 'ask': 16.74, 'ask_volume': 33.0,
                              'bid': 16.73, 'bid_volume': 3.0}
    assert calls == ['605011']


def test_stale_value_is_served_immediately_and_refreshed_in_background(monkeypatch):
    calls = []
    release = asyncio.Event()

    async def fake(code):
        calls.append(code)
        if len(calls) > 1:
            await release.wait()  # 第二次（后台刷新）卡住，读请求也必须立刻返回
            return _upstream_payload('2026-12-17 09:35:05')
        return _upstream_payload()

    monkeypatch.setattr(fl, '_upstream', fake)

    async def scenario():
        first = await fl.read('605011')
        assert first['stale'] is False
        # 让缓存越过 TTL（5 秒）
        ts, payload = fl._cache['605011']
        fl._cache['605011'] = (ts - fl.TTL - 1, payload)
        stale = await asyncio.wait_for(fl.read('605011'), timeout=0.5)
        assert stale['status'] == 'ready' and stale['stale'] is True
        assert stale['age_seconds'] >= fl.TTL
        await asyncio.sleep(0)
        assert len(calls) == 2  # 后台已发起刷新
        release.set()
        await asyncio.sleep(0.05)
        fresh = await fl.read('605011')
        assert fresh['stale'] is False and fresh['time'] == '2026-12-17 09:35:05'

    asyncio.run(scenario())


def test_concurrent_reads_share_one_upstream_call(monkeypatch):
    calls = []

    async def fake(code):
        calls.append(code)
        await asyncio.sleep(0.05)
        return _upstream_payload()

    monkeypatch.setattr(fl, '_upstream', fake)

    async def scenario():
        out = await asyncio.gather(*[fl.read('605011') for _ in range(5)])
        assert all(o['status'] == 'ready' for o in out)
        return len(calls)

    assert asyncio.run(scenario()) == 1


def test_upstream_failure_keeps_recent_cache_and_reports_missing_without_it(monkeypatch):
    state = {'ok': True}

    async def fake(code):
        if state['ok']:
            return _upstream_payload()
        return {'ok': False, 'msg': '网关超时'}

    monkeypatch.setattr(fl, '_upstream', fake)
    first = asyncio.run(fl.read('605011'))
    assert first['status'] == 'ready'

    state['ok'] = False
    ts, payload = fl._cache['605011']
    fl._cache['605011'] = (ts - fl.TTL - 1, payload)

    async def stale_then_expired():
        stale = await fl.read('605011')
        assert stale['stale'] is True and stale['status'] == 'ready'
        await asyncio.sleep(0.05)
        # 超过 STALE_MAX 后不再回旧值
        ts2, payload2 = fl._cache['605011']
        fl._cache['605011'] = (ts2 - fl.STALE_MAX - 1, payload2)
        expired = await fl.read('605011')
        assert expired['status'] == 'missing' and expired['levels'] == []
        assert expired['reason'] == '网关超时'

    asyncio.run(stale_then_expired())
    no_cache = asyncio.run(fl.read('600519'))
    assert no_cache['status'] == 'missing' and 'levels' in no_cache and no_cache['levels'] == []


def test_history_day_never_calls_upstream(monkeypatch):
    async def fake(code):
        raise AssertionError('历史日期不应打上游')

    monkeypatch.setattr(fl, '_upstream', fake)
    out = asyncio.run(fl.read('605011', '2026-12-16'))
    assert out['status'] == 'missing' and out['date'] == '2026-12-16'


def test_upstream_exception_does_not_raise(monkeypatch):
    async def boom(code):
        raise RuntimeError('boom')

    monkeypatch.setattr(fl, '_upstream', boom)
    out = asyncio.run(fl.read('605011'))
    assert out['status'] == 'missing' and out['reason'] == '五档上游请求异常'
