"""The entry gate reads private point-in-time evidence, never the UI or production DB."""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from app.services.disclosure_guard import block_for, screening

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import disclosure_watch

DAY = "2026-12-22"
NOW = datetime.fromisoformat("2026-12-22T09:15:00+08:00")
CODE = "603360"
NAME = "百傲化学"


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setattr(disclosure_watch, "ROOT", tmp_path)
    monkeypatch.setattr(disclosure_watch, "HISTORY", tmp_path / "archive")
    target = tmp_path / "private.json"
    monkeypatch.setenv("GUANMAI_DISCLOSURE_PATH", str(target))
    return target


def event(**overrides):
    return {
        "source": "youzi_news",
        "code": CODE,
        "name": NAME,
        "id": "receipt-1",
        "published_at": "2026-12-21T16:58:11+08:00",
        "received_at": "2026-12-21T22:00:34+08:00",
        "available_at": "2026-12-21T22:00:34+08:00",
        "match": "explicit_code",
        "reason": "其他风险警示",
        "sha256": "a" * 64,
        **overrides,
    }


def publish(path, *events, **overrides):
    snapshot = {
        "source": "youzi_news",
        "day": DAY,
        "asof": NOW.isoformat(),
        "items": [{"code": CODE, "events": events}] if events else [],
        "status": "ready",
        "latest_received_at": "2026-12-22T09:10:01+08:00",
        **overrides,
    }
    path.write_text(json.dumps(snapshot))


def test_preopen_and_buy_are_distinct_checks(path):
    publish(path)
    before = screening(DAY, NOW)
    assert before["status"] == "ready" and not block_for(before, CODE, NAME)
    later = NOW + timedelta(minutes=10)
    publish(
        path,
        event(
            published_at=NOW.isoformat(), received_at=later.isoformat(), available_at=later.isoformat()
        ),
        asof=later.isoformat(),
    )
    assert screening(DAY, NOW)["status"] == "missing"
    hit = block_for(screening(DAY, later), CODE, NAME)
    assert hit["code"] == CODE and hit["received_at"] == later.isoformat()
    assert not before["items"]


def test_ticker_not_name_and_redacted_receipts(path):
    publish(path, event(title="原始新闻不通过交易回执传播"))
    screen = screening(DAY, NOW)
    hit = block_for(screen, CODE + ".SH", "变更简称")
    assert hit["reason"] == "其他风险警示"
    assert hit["id"] == "receipt-1" and "title" not in hit and "events" not in hit
    assert hit["first_available_at"] == "2026-12-21T22:00:34+08:00"
    assert block_for(screen, CODE + ".SZ", NAME) is None
    assert block_for(screen, "600658", NAME) is None


@pytest.mark.parametrize(
    "name", ["ST百傲", "*ST示例", "S*ST示例", "＊st示例", "XD ST示例", "退市甲", "甲退"]
)
def test_status_name_is_independent_of_news(path, name):
    screen = screening(DAY, NOW)
    assert screen["status"] == "missing"
    hit = block_for(screen, CODE, name)
    assert hit["source"] == "security_name" and hit["received_at"] is None
    assert not block_for(screen, "600658", "电子城")


@pytest.mark.parametrize(
    "case",
    [
        {"day": "2026-12-21"},
        {"asof": "2026-12-21T22:00:34+08:00"},
        {"asof": "2026-12-22T09:15:00.000001+08:00"},
        {"source": None},
        {"status": "missing"},
        {"asof": "2026-12-22T09:14:58"},
    ],
)
def test_reject_wrong_or_unconfirmed_snapshot(path, case):
    publish(path, event(), **case)
    screen = screening(DAY, NOW)
    assert screen["status"] == "missing" and not block_for(screen, CODE, NAME)


@pytest.mark.parametrize(
    "invalid",
    [
        {"published_at": "2026-12-20T10:00:00+08:00", "received_at": "2026-12-20T09:15:00+08:00"},
        {"available_at": "2026-12-22T09:15:01+08:00"},
        {"received_at": "2026-12-22T09:15:01+08:00"},
        {"match": "prior_code_and_roster"},
        {"reason": "未受到风险警示"},
        {"reason": "停牌", "detail": "12月21日停牌一天"},
        {"code": "600658"},
        {"published_at": "2026-11-25T16:58:11+08:00"},
    ],
)
def test_no_invalid_or_late_event_veto(path, invalid):
    publish(path, event(**invalid))
    screen = screening(DAY, NOW)
    assert screen["status"] == "partial" and screen["count"] == 0
    assert not block_for(screen, CODE, NAME)


def test_stale_preserves_known_risk_but_no_veto_on_other_codes(path):
    publish(path, event(), status="partial")
    screen = screening(DAY, NOW + timedelta(minutes=6))
    assert screen["status"] == "partial" and screen["stale"]
    assert block_for(screen, CODE, NAME) and not block_for(screen, "600658", "电子城")
    assert screening(DAY, NOW + timedelta(days=1))["status"] == "missing"


def test_future_update_does_not_erase_known_alert(path):
    publish(path, event(), event(reason="停牌", available_at="2026-12-22T10:10:35+08:00"))
    screen = screening(DAY, NOW)
    assert screen["status"] == "partial" and block_for(screen, CODE, NAME)["reason"] == "其他风险警示"


def test_valid_release_only_clears_the_corresponding_alert(path):
    release = event(
        reason="clear_risk",
        published_at="2026-12-22T08:00:00+08:00",
        received_at="2026-12-22T08:10:00+08:00",
        available_at="2026-12-22T08:10:00+08:00",
    )
    publish(path, event(), releases=[release])
    assert not block_for(screening(DAY, NOW), CODE, NAME)
    publish(path, event(), event(reason="监管立案"), releases=[release])
    assert block_for(screening(DAY, NOW), CODE, NAME)["reason"] == "监管立案"
    publish(path, event(), releases=[{**release, "available_at": "2026-12-22T10:00:00+08:00"}])
    assert block_for(screening(DAY, NOW), CODE, NAME)


@pytest.mark.parametrize(
    ("news", "expected"),
    [
        ("公司股票将被实施其他风险警示", "其他风险警示"),
        ("公司股票未被实施其他风险警示", None),
        ("公司股东收到行政处罚事先告知书", None),
        ("公司收到行政处罚事先告知书", "行政处罚事先告知"),
        ("公司股票将于12月22日停牌一天", "停牌"),
    ],
)
def test_private_producer_end_to_end(path, news, expected):
    root = path.parent / "news"
    root.mkdir()
    message = {
        "title": NAME + "：" + news,
        "summary": NAME + "(" + CODE + ".SH)公告称，" + news + "。",
        "date": "2026-12-21",
        "show_time": "2026-12-21 16:58:11",
        "id": "receipt-1",
    }
    source = {
        "day": "2026-12-21",
        "source": "youzi",
        "source_api": "news",
        "status": "ready",
        "ok": True,
        "rows": [message],
        "fetched_at": "2026-12-21T22:00:34+08:00",
    }
    (root / "2026-12-21.json").write_text(json.dumps(source))
    path.write_text(json.dumps(disclosure_watch.collect(NOW)))
    item = block_for(screening(DAY, NOW), CODE, NAME)
    assert (item["reason"] if item else None) == expected


def test_corrupt_input_unavailable(path):
    path.write_text("{")
    assert screening(DAY, NOW)["status"] == "missing"


def test_unreadable_retains_only_same_day_known_positive_until_release(path):
    publish(path, event())
    first = screening(DAY, NOW)
    first["items"].clear()  # One caller cannot mutate the fallback copy.
    path.write_text("{")
    same_day = screening(DAY, NOW + timedelta(minutes=1))
    assert same_day["status"] == "partial" and same_day["stale"]
    assert block_for(same_day, CODE)["retained"]
    assert not block_for(same_day, "600658", NAME)
    assert not block_for(screening(DAY, NOW - timedelta(seconds=1)), CODE)
    assert not block_for(screening("2026-12-23", NOW + timedelta(days=1)), CODE)
    restored = NOW + timedelta(minutes=2)
    release = event(
        reason="clear_risk",
        published_at=NOW.isoformat(),
        received_at=restored.isoformat(),
        available_at=restored.isoformat(),
    )
    publish(path, asof=restored.isoformat(), releases=[release])
    assert not block_for(screening(DAY, restored), CODE)
    publish(path, event())  # Old files cannot reintroduce a released alert.
    assert not block_for(screening(DAY, restored), CODE)
    path.unlink()
    assert screening(DAY, restored)["status"] == "missing"


def test_retained_risks_never_cross_snapshot_roots(path, monkeypatch):
    publish(path, event())
    assert block_for(screening(DAY, NOW), CODE)
    monkeypatch.setenv("GUANMAI_DISCLOSURE_PATH", str(path.with_name("other.json")))
    assert screening(DAY, NOW)["status"] == "missing"


def test_known_one_day_halt(path):
    publish(path, event(reason="停牌", detail="12月22日停牌一天"))
    assert block_for(screening(DAY, NOW), CODE)["reason"] == "停牌"


def reviewed_fixture(folder, **overrides):
    import hashlib
    folder.mkdir(exist_ok=True)
    raw = b"%PDF-1.7 fixture"
    row = event(source="cninfo_reviewed", id="1225735680", match="explicit_code",
                subject="issuer", reason="监管立案", detail="公司收到立案告知书",
                sha256=hashlib.sha256(raw).hexdigest(),
                url="https://static.cninfo.com.cn/finalpage/2026-12-22/1225735680.PDF",
                published_at=DAY+"T00:00:00+08:00", received_at=DAY+"T09:03:10+08:00",
                available_at=NOW.isoformat())
    row.update(overrides)
    (folder / "1225735680.PDF").write_bytes(raw)
    (folder / "1225735680.json").write_text(json.dumps(row))
    return row


def test_reviewed_issuer_receipt_only_after_approval(path):
    from datetime import timedelta
    folder=path.parent / "verified-notices"
    reviewed_fixture(folder)
    assert not disclosure_watch.collect(NOW-timedelta(seconds=1))["items"]
    disclosure_watch.publish(NOW,path.with_name("front.json"))
    path.write_bytes(path.with_name("current.json").read_bytes())
    check=screening(DAY,NOW)
    assert check["status"]=="partial"  # No Youzi snapshot in this fixture.
    hit=block_for(check,CODE)
    assert hit["source"]=="cninfo_reviewed" and hit["reason"]=="监管立案"
    assert hit["received_at"]==DAY+"T09:03:10+08:00"
    assert hit["available_at"]==NOW.isoformat()
    assert not block_for(check,"600658")
    assert "sha256" not in path.with_name("front.json").read_text()
    (folder / "1225735680.PDF").write_bytes(b"%PDF-1.7 mismatched")
    data=disclosure_watch.collect(NOW)
    assert data["invalid_filing"] and not data["items"]


@pytest.mark.parametrize("bad", [
    {"subject":"shareholder"}, {"url":"https://example.org/file"}, {"match":"prior_code_and_roster"},
    {"withdrawn_at":NOW.isoformat()}, {"source":"unknown"}, {"reason":"业绩下降"},
    {"code":"600000.SH"}, {"id":"../1225735680"}, {"available_at":DAY+"T09:00:00+08:00"}
])
def test_unverified_or_released_notice_not_accepted(path,bad):
    reviewed_fixture(path.parent/"verified-notices", **bad)
    assert not disclosure_watch.collect(NOW)["items"]


def test_price_risk_is_not_st_or_next_session_halt(path):
    from datetime import timedelta
    reviewed_fixture(path.parent/"verified-notices",reason="面值退市风险提示")
    assert disclosure_watch.collect(NOW)["items"][0]["reason"]=="面值退市风险提示"
    assert not disclosure_watch.collect(NOW+timedelta(days=1))["items"]
