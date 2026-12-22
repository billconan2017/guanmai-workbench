import asyncio
from datetime import datetime
import json

import httpx
import pytest

from app.services import fuyao_panels as f


DAY = "2026-12-18"
NOW = datetime.fromisoformat(DAY + "T09:26:00+08:00")
STAMP = int(NOW.timestamp() * 1000)
MIDNIGHT = int(NOW.replace(hour=0, minute=0).timestamp() * 1000)
ROW = dict(thscode="600519.SH", ticker="600519", name="贵州茅台")
FINAL = dict(timestamp=STAMP, auction_phase="closed", data_status="final", total=1,
             item=[dict(ROW, auction_price=1490, auction_amount=53342000, auction_volume_ratio=1.692)])


def ok(data):
    return httpx.Response(200, json={"code": 0, "data": data})


@pytest.fixture
def wire(monkeypatch, tmp_path):
    responses, sent = [], []

    async def calendar():
        return ["2026-12-17", DAY, "2026-12-21"]

    def get(self, url, *, params, headers):
        assert headers["X-api-key"] == "fixture"
        sent.append((url, params.copy()))
        return responses.pop(0)

    monkeypatch.setenv("GUANMAI_FUYAO_ROOT", str(tmp_path))
    monkeypatch.setattr(f.market_session, "stored_calendar", calendar)
    monkeypatch.setattr(f.fuyao, "_credential", lambda: "fixture")
    monkeypatch.setattr(f.httpx.Client, "get", get)
    monkeypatch.setattr(f, "_now", lambda: NOW)
    return responses, sent


async def test_frozen_auction_one_batch_one_success_for_concurrent_runs(monkeypatch, wire):
    responses, sent = wire

    async def candidates(day, previous):
        assert (day, previous) == (DAY, "2026-12-17")
        return ["600519", "920097", "600519"], "auction_poll"

    monkeypatch.setattr(f, "_candidates", candidates)
    responses.append(ok(FINAL))
    runs = await asyncio.gather(*(f.collect("auction", DAY) for _ in range(4)))
    assert sum(d["requests"] for d in runs) == 1
    assert len(sent) == 1 and sent[0][1] == dict(stage="final", thscodes="600519.SH,920097.BJ")
    data = f.read("auction", DAY)
    assert data["status"] == "partial" and data["missing_codes"] == ["920097"]
    assert data["provider_at"] == NOW.isoformat() and data["source_at"] is None
    assert data["received_at"] == NOW.isoformat() and data["pool"] == "auction_poll"
    assert data["items"][0]["auction_amount"] == 53342000
    assert "fixture" not in f._path("auction", DAY).read_text()
    assert f.read("auction", "2026-12-17")["status"] == "missing"


async def test_no_rollback_on_weekend_old_day_or_before_match(wire, monkeypatch):
    for now, day in [(NOW, "2026-12-17"), (NOW.replace(hour=9, minute=24), DAY),
                     (NOW.replace(day=19), "2026-12-19"), (NOW, "2026-12-21")]:
        monkeypatch.setattr(f, "_now", lambda: now)
        result = await f.collect("auction", day, codes=["600519"])
        assert result["status"] == "missing" and not result["requests"]
    assert not wire[1]


@pytest.mark.parametrize("changed", [
    {"timestamp": STAMP - 86400000}, {"timestamp": STAMP - 180000},
    {"data_status": "not_ready"}, {"date": "2026-12-17"},
    {"auction_phase": "live"}, {"auction_phase": None},
    {"item": [dict(ROW, thscode="600519.SZ", auction_price=1)]},
    {"item": [dict(ROW, auction_price=0)]}, {"item": FINAL["item"] * 2},
])
async def test_bad_final_never_published(wire, changed):
    wire[0].append(ok({**FINAL, **changed}))
    data = await f.collect("auction", DAY, codes=["600519"])
    assert data["status"] == "missing" and data["reason"]
    assert not f._path("auction", DAY).exists()


async def test_invalid_candidates_fail_before_wire_and_ready_final_is_accepted(wire):
    for candidates in [[], ["000001.SH"], [f"600{n:03d}" for n in range(101)]]:
        result = await f.collect("auction", DAY, codes=candidates)
        assert result["reason"] == "invalid_universe" and not result["requests"]
    wire[0].append(ok(dict(FINAL, auction_phase="final", data_status="ready")))
    data = await f.collect("auction", DAY, codes=["600519"])
    assert data["status"] == "ready" and len(wire[1]) == 1


async def test_historical_benchmark_requires_echoed_date(wire, monkeypatch):
    responses, sent = wire
    monkeypatch.setattr(f, "_now", lambda: NOW.replace(day=20))
    data = dict(timestamp=STAMP, date=DAY, date_ms=MIDNIGHT, item=[dict(ROW, auction_pct=-1.22)])
    responses.extend([ok(dict(data, date_ms=MIDNIGHT-86400000)), ok(data)])
    assert (await f.collect("benchmark", DAY))["status"] == "missing"
    rows = await f.collect("benchmark", DAY)
    assert rows["status"] == "ready" and rows["items"][0]["auction_pct"] == -1.22
    assert rows["source_at"] is None and sent[1][1] == {"date": DAY}
    assert f.read("auction", DAY)["status"] == "missing"


async def test_limit_up_serial_pagination_and_day_binding(wire, monkeypatch):
    responses, sent = wire
    assert (await f.collect("limit_up", DAY))["reason"] == "not_final_yet"
    monkeypatch.setattr(f, "_now", lambda: NOW.replace(day=20))
    for page, row in enumerate([ROW, dict(thscode="920097.BJ", ticker="920097", name="测试")], 1):
        responses.append(ok(dict(timestamp=STAMP + 2*86400000, pagination=dict(page=page, total=2, pages=2),
                                 item=[dict(row, last_price=64.79, continue_day_cnt=1)])))
    data = await f.collect("limit_up", DAY)
    assert data["status"] == "ready" and data["count"] == data["requests"] == 2
    assert data["source_at"].startswith("2026-12-20") and data["day"] == DAY
    assert [r[1] for r in sent] == [dict(date_ms=MIDNIGHT, page=i, size=200) for i in (1, 2)]
    assert (await f.collect("limit_up", DAY))["requests"] == 0


@pytest.mark.parametrize("http,code,msg", [(429, 4001, "daily_limited"), (200, 4001, "rate_limited"),
                                         (429, None, "slow"), (200, 2003, "private-message")])
async def test_quota_and_permission_errors_stop_before_publish(wire, http, code, msg):
    wire[0].append(httpx.Response(http, json={"code": code, "message": msg, "data": FINAL}))
    data = await f.collect("auction", DAY, codes=["600519"])
    assert data["status"] == "missing" and len(wire[1]) == 1
    assert not f._path("auction", DAY).exists() and "private-message" not in json.dumps(data)
    if msg == "daily_limited":
        assert (await f.collect("auction", DAY, codes=["600519"]))["requests"] == 0


def test_read_rejects_wrong_day_and_path_traversal(wire):
    with pytest.raises(ValueError):
        f.read("../secret", DAY)
    path = f._path("auction", DAY)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(dict(source="fuyao", kind="auction", day="2026-12-17",
                                    status="ready", items=[ROW], count=1)))
    assert f.read("auction", DAY)["status"] == "missing"
