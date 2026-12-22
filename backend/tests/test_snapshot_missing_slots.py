"""Regression clocks for the 09:50 gap and the delayed 13:17 recovery."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.chart_feed import collector, snapshot_curve
from app.liangmai.sampling_window import PRIMARY, ALTERNATE, SnapshotPreference
from app.services import market_minute_store, workbench
from app.services.session_hot import hot
from app.youzi import service

DAY = "2026-12-22"


def at(hms):
    return datetime.fromisoformat(f"{DAY}T{hms}+08:00")


async def test_still_fresh_does_not_imply_this_minute_is_sampled(monkeypatch):
    job = collector.Collector.__new__(collector.Collector)
    job._elect = lambda: True
    job._calendar = AsyncMock(return_value=[DAY])
    fetch = AsyncMock()
    write = AsyncMock(return_value=5000)
    monkeypatch.setattr(service, "realtime_daily_snapshot", fetch)
    monkeypatch.setattr(market_minute_store, "write_youzi_snapshot", write)
    monkeypatch.setattr(snapshot_curve, "refresh", AsyncMock())
    monkeypatch.setattr(hot, "invalidate", lambda *_: None)

    async def slot(now, source=None, code=None):
        job.clock = lambda: at(now)
        if source:
            rows = [dict(dm=f"{i:06d}", src="youzi", t=at(source).isoformat(),
                         p=10, v=1000, amt=100000, pc=0) for i in range(5000)]
            fetch.return_value = dict(status="ready", cached=False, payload=rows,
                                      fetched_at=at(now).isoformat())
        else:
            fetch.return_value = dict(status="empty", code=code)
        await job.youzi_snapshot_slot()

    await slot("09:49:53", "09:49:31")
    for t in ("09:50:08", "09:50:18", "09:50:31"):
        await slot(t)
    assert fetch.await_count == 1
    await slot("09:50:38")
    await slot("09:50:40")
    assert fetch.await_count == 2
    opts = fetch.await_args.kwargs
    assert opts["not_before"] == at("09:50:00")
    assert opts["receive_before"] == at("09:50:53") and opts["min_live_rows"] == 5000
    await slot("09:50:53", "09:49:31")
    assert job._yz_covered == at("09:49:00")
    await slot("09:51:08")
    await slot("09:51:18", "09:50:55")
    await slot("09:51:21")
    assert fetch.await_count == 5 and job._yz_covered == at("09:50:00")
    assert fetch.await_args.kwargs["not_before"] == at("09:50:00")
    assert fetch.await_args.kwargs["receive_before"] == at("09:51:43")
    await slot("09:51:31")
    await slot("09:51:38", "09:51:12")
    assert job._yz_covered == at("09:51:00")
    await slot("09:51:53", code="http_429")
    n = fetch.await_count
    for t in ("09:52:08", "09:52:18", "09:52:38", "11:30:18", "12:00:38", "13:00:38"):
        await slot(t)
    assert fetch.await_count == n


async def test_extra_poll_does_not_publish_late_duplicate_or_partial_packet(monkeypatch):
    now = at("09:50:41")
    monkeypatch.setattr(service, "datetime", SimpleNamespace(now=lambda tz: now))
    saved = AsyncMock(return_value={"status": "ready"})
    monkeypatch.setattr(workbench, "save_evidence", saved)
    one = dict(code="002045", 最新价=10, 涨跌幅=0, 成交量=25, 成交额=25000,
               uptime="2026-12-22 09:50:10")
    two = dict(one, code="600198")
    raw = [one, one, dict(two, 成交额=0), dict(one, code="600197", uptime="2026-12-22 09:49:59")]
    monkeypatch.setattr(service, "call_retry", AsyncMock(return_value={"ok": True, "data": raw}))

    async def poll():
        return await service.realtime_daily_snapshot(DAY, refresh=True, fast=True,
            not_before=at("09:50:00"), receive_before=at("09:50:53"), min_live_rows=2)

    assert (await poll())["status"] == "insufficient"
    raw[2] = two
    now = at("09:50:53")
    assert (await poll())["status"] == "late"
    saved.assert_not_awaited()
    now = at("09:50:51")
    assert (await poll())["count"] == 2
    saved.assert_awaited_once()


def test_recovery_uses_recent_verified_transport_without_a_second_probe():
    pref = SnapshotPreference()
    for t, src in (("13:02:16", ALTERNATE), ("13:03:13", ALTERNATE), ("13:11:19", PRIMARY)):
        pref.observe(at(t), src, src, 5400, True)
    pref.observe(at("13:12:59"), PRIMARY, None, 0, False)
    pref.observe(at("13:14:19"), PRIMARY, PRIMARY, 5400, False)
    assert pref.first(at("13:17:19"), 2) == ALTERNATE
    assert pref.first(at("13:18:59"), 3) == PRIMARY
    assert pref.first(at("13:23:20"), 2) == PRIMARY
    assert pref.first(at("09:42:00"), 2) == PRIMARY
