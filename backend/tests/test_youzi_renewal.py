"""Renewals reuse the configured key. All upstream responses and time are local fakes."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.youzi import client as yc


@pytest.fixture
def gateway(monkeypatch):
    settings = SimpleNamespace(youzi_base="https://example.invalid", youzi_key="fixture-only")
    clock = SimpleNamespace(now=1000)
    wire = AsyncMock()
    client = yc.YouziClient()
    monkeypatch.setattr(yc, "get_settings", lambda: settings)
    monkeypatch.setattr(yc, "time", SimpleNamespace(monotonic=lambda: clock.now,
                                                    strftime=lambda fmt: "2026-12-21"))
    monkeypatch.setattr(yc, "youzi", client)
    monkeypatch.setattr(client, "_client", AsyncMock(return_value=wire))
    return client, wire, clock, settings


def response(message, *, success=False, http=200):
    return httpx.Response(http, json={"status": "成功" if success else "失败", "msg": message,
                                     "columns": ["price"], "datas": [[9.5]] if success else []})


async def test_valid_success_with_expiry_notice_and_unrelated_business_error(gateway):
    client, wire, _, _ = gateway
    wire.get.return_value = response("会员到期日 2027-02-20，原套餐已到期", success=True)
    assert (await client.call("/quotes"))["data"] == [{"price": 9.5}]
    wire.get.return_value = response("查询错误，会员到期日 2027-02-20")
    assert (await client.call("/fund"))["code"] == "business_error"
    assert client.access("/fund") == "configured"
    wire.get.return_value = response("请稍后重试", success=True, http=429)
    assert (await client.call("/quotes"))["code"] == "http_429"
    assert client.access("/quotes") == "configured"


@pytest.mark.parametrize("notice", ["本接口授权已过期", "该接口套餐已到期", "未开通此接口",
                                    "该接口的授权已过期", "接口未授权"])
async def test_path_denial_does_not_block_other_products(gateway, notice):
    client, wire, clock, _ = gateway
    wire.get.return_value = response(notice)
    for _ in range(6):
        assert (await yc.call_retry("/fund", backoff=0))["code"] == "access_denied"
    assert wire.get.await_count == 1
    wire.get.return_value = response("已续期", success=True)
    assert (await client.call("/quotes"))["ok"]
    assert client.access("/fund") == "access_denied"
    clock.now += yc.AUTH_COOLDOWN
    assert (await client.call("/fund"))["ok"]
    assert client.access("/fund") == "configured"
    assert client.usage()["remote_calls"] == 3


async def test_same_day_single_account_probe_bypasses_cache_and_releases_all(gateway):
    client, wire, clock, _ = gateway
    wire.get.return_value = response("", success=True)
    await client.call("/quotes", ttl=3600)
    wire.get.return_value = response("您的会员已到期")
    assert (await client.call("/fund"))["code"] == "expired"
    clock.now += yc.AUTH_COOLDOWN - 1
    assert (await client.call("/quotes", ttl=3600))["code"] == "expired"
    assert wire.get.await_count == 2
    clock.now += 1
    started, release = asyncio.Event(), asyncio.Event()

    async def renewed(*args, **kwargs):
        started.set()
        await release.wait()
        return response("订阅到期时间 2027-02-20", success=True)

    wire.get.side_effect = renewed
    probe = asyncio.create_task(client.call("/quotes", ttl=3600))
    await asyncio.wait_for(started.wait(), timeout=1)
    blocked = await asyncio.gather(*(client.call(f"/sector{i}") for i in range(20)))
    assert all(row["code"] == "expired" for row in blocked)
    assert wire.get.await_count == 3
    release.set()
    assert (await probe)["ok"]
    assert client.access("/fund") == "configured"
    assert (await client.call("/fund"))["ok"]
    assert wire.get.await_count == client.usage()["remote_calls"] == 4


async def test_failed_probe_cools_down_then_narrows_refusal(gateway):
    client, wire, clock, _ = gateway
    wire.get.return_value = response("套餐已过期")
    await client.call("/quotes")
    clock.now += yc.AUTH_COOLDOWN
    wire.get.side_effect = httpx.ReadTimeout("fixture")
    assert (await client.call("/quotes"))["code"] == "timeout"
    assert (await client.call("/fund"))["code"] == "expired"
    assert wire.get.await_count == 2
    clock.now += yc.AUTH_COOLDOWN
    wire.get.side_effect = None
    wire.get.return_value = response("Unauthorized", http=403)
    assert (await client.call("/fund"))["code"] == "access_denied"
    assert client.access("/quotes") == "configured"
    assert client.access("/fund") == "access_denied"


async def test_key_change_discards_old_cache_and_refusal(gateway):
    client, wire, _, settings = gateway
    wire.get.return_value = response("", success=True)
    await client.call("/quotes", ttl=3600)
    wire.get.return_value = response("密钥无效", http=401)
    assert (await client.call("/fund"))["code"] == "invalid_key"
    settings.youzi_key = "new-fixture"
    wire.get.return_value = response("", success=True)
    assert (await client.call("/quotes", ttl=3600))["ok"]
    assert wire.get.await_count == 3
