"""Offline contracts for the isolated Liangmai 09-09 verification script."""
import csv
from datetime import datetime
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.liangmai import client
from app.liangmai.bucket import history_lane


spec = importlib.util.spec_from_file_location("minute_recheck", Path(__file__).resolve().parents[2] /
                                             "scripts/verify_minute_sessions.py")
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)
REF = (10, 10, 10, 10, 241, 241000)
OBSERVED = datetime(2026, 12, 20, 15, tzinfo=job.SH)


def _rows():
    return [dict(t=f"{job.DAY} {time}:00", o=10, h=10, l=10, c=10, v=1, a=1000, private="discard")
            for time in job.TIMES]


def test_priority_and_reference_guard(tmp_path):
    file = tmp_path / "plan.csv"
    refs = {}
    with file.open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["code", *("f" + k for k in job.FIELDS), *job.FIELDS])
        for i, changed in enumerate((REF, (*REF[:4], 250, 241000), (10, 11, *REF[2:]), (*REF[:5], 302000))):
            code = f"60000{i}"
            writer.writerow([code, *REF, *changed])
            refs[code + ".SH"] = REF
    assert [x["code"] for x in job.plan(file, refs)] == ["600003", "600002", "600001"]
    refs.pop("600001.SH")
    with pytest.raises(ValueError):
        job.plan(file, refs)


def test_241_rows_only_unadjusted_one_day():
    out = job.validate("600001", job.DAY, _rows(), REF, OBSERVED)
    assert out["status"] == "ready" and out["observed_at"] == OBSERVED.isoformat()
    assert len(out["items"]) == 241 and out["items"][0]["t"].endswith("09:30:00")
    assert out["items"][-1]["t"].endswith("15:00:00")
    assert not any("private" in x for x in out["items"])
    assert out["checks"]["ohlc_match"]
    assert out["checks"]["amount_yuan_delta"] == out["checks"]["volume_lots_delta"] == 0


@pytest.mark.parametrize("bad", [
    {"o": None}, {"v": -1}, {"a": float("nan")}, {"o": 12}, {"cq": "f"}, {"code": "000001"},
    {"t": "2026-09-08 09:31:00"}, {"t": "2026-09-09 09:30:00"}, {"a": 1300}, {"v": 4},
    {"h": 11}, {"a": 0}, {"v": 0},
])
def test_invalid_or_mismatched_bar_cannot_publish(bad):
    rows = _rows()
    rows[1].update(bad)
    out = job.validate("600001", job.DAY, rows, REF, OBSERVED)
    assert out["status"] == "invalid" and out["items"] == []
    assert job.validate("600001", job.DAY, rows[:-1], REF, OBSERVED)["reason"] == "wrong_count"


@pytest.fixture
def fake(monkeypatch):
    calls = []

    class Gateway:
        gateway = "https://liangmai.pro/api/gateway"
        settings = SimpleNamespace(liangmai_token=True)
        error = None

        async def connect(self):
            pass

        async def close(self):
            pass

        async def chart_request(self, api, params, *, timeout, on_attempt):
            assert history_lane.get() == "historical" and api == "kline_vip_history"
            assert params["interval"] == "1" and params["cq"] == "n"
            assert params["lt"] == 241 and params["st"] == "20260909092900"
            assert params["et"] == "20260909150000" and timeout <= 20 and on_attempt is None
            calls.append(params["full_code"])
            return dict(ok=not self.error, code=self.error or 0, data=_rows(), _meta={"remoteCalls": 1})

    gateway = Gateway()
    monkeypatch.setattr(client, "liangmai", gateway)
    monkeypatch.setattr(job, "_now", lambda: OBSERVED)
    return gateway, calls


@pytest.mark.asyncio
async def test_resume_and_reverify_without_duplicate_calls(tmp_path, fake):
    _, calls = fake
    requests = [dict(code="600001"), dict(code="600002")]
    refs = {"600001.SH": REF, "600002.SH": REF}
    result = await job.acquire(job.DAY, requests, refs, tmp_path, 1)
    assert result["ready"] == 1 and result["upstream_calls"] == 1
    assert history_lane.get() is None
    result = await job.acquire(job.DAY, requests, refs, tmp_path, 1)
    assert result["skipped_ready"] == 1 and result["ready"] == 1
    assert calls == ["600001.SH", "600002.SH"]
    result = await job.acquire(job.DAY, requests, refs, tmp_path, 5)
    assert result["skipped_ready"] == 2 and "attempted" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [429, 500, 502])
async def test_gateway_failure_stops_and_persists_cooldown(tmp_path, fake, error):
    gateway, calls = fake
    gateway.error = error
    requests = [dict(code="600001"), dict(code="600002")]
    refs = {"600001.SH": REF, "600002.SH": REF}
    result = await job.acquire(job.DAY, requests, refs, tmp_path, 10)
    assert result["stopped"] == str(error) and len(calls) == 1
    assert not (tmp_path / job.DAY / "600001.json").exists()
    failed = json.loads((tmp_path / job.DAY / "failed/600001.json").read_text())
    assert failed["reason"] == str(error) and failed["status"] == "failed"
    assert (await job.acquire(job.DAY, requests, refs, tmp_path, 10))["stopped"] == "cooldown"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_calendar_blocks_open_day_and_allows_closed_day(tmp_path, fake, monkeypatch):
    _, calls = fake
    calendar = tmp_path / "calendar.csv"
    calendar.write_text("交易所,日期,是否交易\nSSE,2026-12-21,交易\nSSE,2026-10-01,休市\n")
    monkeypatch.setattr(job, "CALENDAR", calendar)
    job._trading_day.cache_clear()
    monday = datetime(2026, 12, 21, 8, 45, tzinfo=job.SH)
    assert job._protected(monday) and job._protected(monday.replace(hour=16, minute=35))
    assert not job._protected(monday.replace(hour=16, minute=36))
    assert not job._protected(monday.replace(month=10, day=1))
    monkeypatch.setattr(job, "_now", lambda: monday)
    result = await job.acquire(job.DAY, [dict(code="600001")], {"600001.SH": REF}, tmp_path, 5)
    assert not calls and result["stopped"] == "market_window"


@pytest.mark.asyncio
async def test_rolling_budget_survives_restart(tmp_path, fake, monkeypatch):
    _, calls = fake
    assert job.PER_MINUTE == 80
    waited = []

    async def sleep(t):
        waited.append(t)

    monkeypatch.setattr(job.asyncio, "sleep", sleep)
    job._save(tmp_path / "budget.json", {"completed": [job.time.time() - 58] * 80})
    await job.acquire(job.DAY, [dict(code="600001")], {"600001.SH": REF}, tmp_path, 1)
    assert len(waited) == 1 and 1.9 < waited[0] < 2.2 and len(calls) == 1


@pytest.mark.asyncio
async def test_disputed_bj_stays_flagged_without_stopping_supported_symbols(tmp_path, fake):
    _, calls = fake
    requests = [dict(code="920268"), dict(code="600001")]
    job.write_disputes(tmp_path, job.DAY, requests)
    result = await job.acquire(job.DAY, requests, {"600001.SH": REF, "920268.BJ": REF}, tmp_path, 1)
    assert calls == ["600001.SH"]
    assert result["ready"] == result["unsupported_bj"] == 1 and not result["stopped"]
    assert "920268" in json.loads((tmp_path / job.DAY / "disputed.json").read_text())["codes"]
    assert not (tmp_path / job.DAY / "920268.json").exists()
