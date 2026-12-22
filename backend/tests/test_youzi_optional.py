"""No paid Youzi access is needed to read archives or run THS collection."""
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.chart_feed import fuyao_jobs
from app.routers import youzi as routes
from app.services import fuyao_panels as fy
from app.youzi import client as yc

DAY = "2026-12-18"
AT = datetime.fromisoformat(DAY + "T09:26:05+08:00")


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    settings = SimpleNamespace(youzi_base="https://example.invalid", youzi_key="")
    client = yc.YouziClient()
    wire = AsyncMock()
    monkeypatch.setattr(yc, "get_settings", lambda: settings)
    monkeypatch.setattr(client, "_client", AsyncMock(return_value=wire))
    for module in (yc, routes, routes.mkt, routes.svc):
        monkeypatch.setattr(module, "youzi", client)
    monkeypatch.setenv("GUANMAI_FUYAO_ROOT", str(tmp_path / "ths"))
    monkeypatch.setenv("GUANMAI_FUYAO_DAILY_ROOT", str(tmp_path / "daily"))
    return settings, client, wire


@pytest.mark.parametrize("http,body,blocked", [
    (200, {"status": "失败", "error": "您的会员已到期"}, "expired"),
    (200, {"status": "失败", "msg": "无权限访问当前接口"}, "access_denied"),
    (401, {}, "invalid_key"),
    (403, {}, "access_denied"),
])
async def test_refusal_short_circuits_until_key_change(isolated, http, body, blocked):
    config, client, wire = isolated
    config.youzi_key = "first"
    wire.get.return_value = httpx.Response(http, json=body)
    path = routes.svc.AUCTION_PATH
    for _ in range(3):
        packet = await yc.call_retry(path, backoff=0)
        assert packet["code"] == blocked and "first" not in str(packet)
    assert client.usage()["remote_calls"] == wire.get.await_count == 1
    assert client.access(routes.mkt.DAILY_ALL_PATH) == ("configured" if blocked == "access_denied" else blocked)
    config.youzi_key = "second"
    wire.get.return_value = httpx.Response(200, json={"status": "成功", "data": [{"x": 1}]})
    assert (await client.call(path))["ok"] and wire.get.await_count == 2


async def test_unconfigured_reads_archive_but_never_probes_or_mixes(isolated, monkeypatch):
    _, client, wire = isolated
    assert (await yc.call_retry("/daily"))["code"] == "not_configured"
    monkeypatch.setattr(routes.panels, "deliver", AsyncMock(side_effect=AssertionError("network")))
    body = dict(day=DAY, status="ready", rows=[{"name": "历史存档"}], summary={"count": 1})
    stored = AsyncMock(return_value=body)
    monkeypatch.setattr(routes.svc, "auction_snapshot", stored)
    for router in (routes.router, routes.review_router):
        endpoint = next(r.endpoint for r in router.routes if r.path.endswith("/auction-snapshot"))
        output = await endpoint(date.fromisoformat(DAY), refresh=True, limit=0)
        assert output["rows"] == body["rows"] and "independent_reference" not in output
        assert output["source_access"] == "not_configured"
        stored.assert_called_with(DAY, refresh=False)
    assert client.usage()["remote_calls"] == 0 and not wire.mock_calls


@pytest.mark.parametrize("expired", [False, True])
async def test_ths_job_and_local_only_links_survive_optional_source(isolated, monkeypatch, expired):
    config, client, wire = isolated
    if expired:
        config.youzi_key = "stub"
        wire.get.return_value = httpx.Response(200, json={"status": "失败", "error": "套餐已过期"})
        assert (await client.call(routes.svc.AUCTION_PATH))["code"] == "expired"
    calendar = AsyncMock(return_value=[DAY])
    owner = SimpleNamespace(clock=lambda: AT, _elect=lambda: True, _calendar=calendar)
    monkeypatch.setattr(fy.market_session, "stored_calendar", calendar)
    monkeypatch.setattr(fy, "_now", lambda: AT)
    monkeypatch.setattr(fy, "_candidates", AsyncMock(return_value=(["600519"], "auction_poll")))
    monkeypatch.setattr(fy.fuyao, "_credential", lambda: "fixture")
    sent = []
    def get(self, url, *, params, headers):
        sent.append(params)
        return httpx.Response(200, json={"code": 0, "data": dict(
            timestamp=int(AT.timestamp()*1000), auction_phase="final", data_status="ready", total=1,
            item=[dict(ticker="600519", thscode="600519.SH", name="测试", auction_price=1)])})
    monkeypatch.setattr(httpx.Client, "get", get)
    assert (await fuyao_jobs.run(owner, "auction"))["status"] == "ready"
    empty = dict(day=DAY, status="missing", summary=None, rows=[])
    result = await routes._access_note(empty, DAY)
    assert result["status"] == "missing" and result["summary"] is None and result["rows"] == []
    assert result["independent_reference"]["available"] == {"auction": 1}
    assert result["source_access"] == ("expired" if expired else "not_configured")
    assert not routes._references("2026-12-17", False)["available"]
    assert wire.get.await_count == int(expired)
    assert len(sent) == 1


async def test_daily_summary_is_not_replaced_by_ths_prices(isolated, monkeypatch):
    monkeypatch.setattr(fuyao_jobs.fuyao_daily, "status", lambda: dict(status="ready", last_day=DAY))
    monkeypatch.setattr(routes.local_panels, "market_daily", AsyncMock(return_value=dict(
        day=DAY, status="missing", rows=[], summary=None)))
    endpoint = next(r.endpoint for r in routes.router.routes if r.path.endswith("/market-daily"))
    result = await endpoint(date.fromisoformat(DAY), limit=0)
    assert result["independent_reference"]["daily_archive_end"] == DAY
    assert result["summary"] is None and result["rows"] == []
    assert not isolated[2].mock_calls


async def test_no_wait_between_disabled_auction_attempts(isolated, monkeypatch, tmp_path):
    from app.chart_feed.collector import Collector
    from app.chart_feed.store import ParquetStore
    worker = Collector(store=ParquetStore(tmp_path/"bars"), clock=lambda: AT)
    monkeypatch.setattr(worker, "_elect", lambda: True)
    monkeypatch.setattr(worker, "_calendar", AsyncMock(return_value=[DAY]))
    fake = AsyncMock(return_value=dict(ok=False, code="expired"))
    monkeypatch.setattr(routes.svc, "auction_snapshot", fake)
    monkeypatch.setattr("asyncio.sleep", AsyncMock(side_effect=AssertionError("retry")))
    await worker.youzi_auction()
    fake.assert_awaited_once()
