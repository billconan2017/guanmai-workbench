"""Outage acceptance is a timing audit, not an opportunity to request or backdate a packet."""

import asyncio
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools import drill_feed_outage as drill

AT = datetime.fromisoformat("2026-12-21T13:15:38.646513+08:00")
S = timedelta(seconds=1)
ROSTER = {str(600000 + i) for i in range(5000)}


def packet(at=AT, count=4500, **fields):
    return [
        {"dm": str(600000 + i), "t": at.isoformat(), "pc": 1, "p": 5, "v": 120, "amt": 60000, **fields}
        for i in range(count)
    ]


def receipt(rows, seen=AT + S, quality="ok"):
    return (17, seen + S / 100, seen, seen - S / 2, quality, rows)


def test_true_source_minute_counts_only_dated_roster_and_no_duplicate_names():
    payload = packet(count=4499)
    payload += [payload[0], {"dm": "605551", "p": 5, "t": AT.isoformat(), "v": 120, "pc": 1}]
    payload += [{**payload[0], "dm": "604499", "t": (AT - 60 * S).isoformat()}]
    measured = drill._assess(receipt(payload), drill.PRIMARY, AT, AT + 2 * S, ROSTER)
    assert measured["fresh_n"] == 4499 and not measured["accepted"]
    measured = drill._assess(receipt(packet()), drill.PRIMARY, AT, AT + 2 * S, ROSTER)
    assert measured["fresh_n"] == 4500 and measured["accepted"]
    assert measured["received_at"] == (AT + S).isoformat()


@pytest.mark.parametrize(
    "reason",
    [
        "old",
        "archive_late",
        "future",
        "after_60",
        "repeat",
        "missing_attempt",
        "stale_source",
        "not_receiver",
        "youzi",
        "future_tick",
    ],
)
def test_no_late_cached_mixed_or_repeated_recovery(reason):
    row = list(receipt(packet()))
    if reason == "old":
        row = list(receipt(packet(), AT - S))
    elif reason == "archive_late":
        row[2] = AT - S
    elif reason == "future":
        row[1] = AT + 4 * S
    elif reason == "after_60":
        row = list(receipt(packet(), AT + 61 * S))
    elif reason == "repeat":
        row[4] = "repeat"
    elif reason == "missing_attempt":
        row[3] = None
    elif reason == "stale_source":
        row[-1] = packet(AT - 180 * S)
    elif reason == "not_receiver":
        row[2] = None
    elif reason == "youzi":
        row[-1] = packet(src="youzi")
    elif reason == "future_tick":
        row[-1] = packet(AT + 2 * S)
    now = AT + 62 * S if reason == "after_60" else AT + 3 * S
    assert not drill._assess(row, drill.PRIMARY, AT, now, ROSTER)["accepted"]


@pytest.mark.parametrize(
    ("seconds", "outage", "calls", "codes", "passed"),
    [
        (60, 180, 0, 4500, True),
        (60.001, 180, 0, 4500, False),
        (59, 179.99, 0, 4500, False),
        (59, 180, 1, 4500, False),
        (58, 180, 0, 4499, False),
    ],
)
def test_hard_gate(seconds, outage, calls, codes, passed):
    info = drill._assess(receipt(packet()), drill.PRIMARY, AT, AT + 2 * S, ROSTER)
    status = {"fresh_n": codes, "phase": "live", "source_at": info["source_at"]}
    check = drill._verdict(True, info, status, seconds, outage, calls)
    assert all(check.values()) == passed
    assert not drill._verdict(False, info, status, seconds, outage, calls)["remote_recovery_verified"]
    assert not drill._verdict(True, None, status, seconds, outage, calls)["recovery_ok"]


def test_only_a_new_qualified_packet_exits_and_both_times_are_recorded():
    t = datetime.now(drill.SH).replace(hour=13, minute=15, second=38)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return t + 4 * S

    from unittest.mock import patch

    calls = []

    def read(day, api, after, last_id):
        assert api == drill.PRIMARY and after == t
        calls.append(last_id)
        if last_id == 0:
            return receipt(packet(t, count=5), seen=t + S)
        return (18, *receipt(packet(t), seen=t + 3 * S)[1:])

    log = {}
    with patch.object(drill, "datetime", Clock):
        data = asyncio.run(
            drill._observe(t.date().isoformat(), drill.PRIMARY, ROSTER, t, time.monotonic() + 5, log, read)
        )
    assert len(data) == 4500
    assert calls == [0, 17]
    assert log["first_received_at"] == (t + S).isoformat()
    assert log["qualified_receipt"]["received_at"] == (t + 3 * S).isoformat()
    assert log["qualified_at"] == (t + 4 * S).isoformat()


def test_youzi_is_a_separate_observation_not_a_liangmai_recovery():
    info = drill._assess(receipt(packet(src="youzi")), drill.YOUZI, AT, AT + 2 * S, ROSTER)
    assert info["fresh_n"] == 4500
    assert not drill._verdict(True, info, {"fresh_n": 4500, "phase": "live"}, 2, 180, 0)["recovery_ok"]


def test_recovered_coverage_must_come_from_exact_qualified_transport():
    info = drill._assess(receipt(packet()), drill.PRIMARY, AT, AT + 2 * S, ROSTER)
    status = {"fresh_n": 4500, "phase": "live", "source_at": (AT - 60 * S).isoformat()}
    assert not drill._verdict(True, info, status, 2, 180, 0)["recovery_ok"]


@pytest.mark.parametrize(("delay", "wait", "ok"), [(180, 180, True), (180, 179.99, False), (179, 180, False)])
def test_actual_second_failure_cooldown_enforced(delay, wait, ok):
    log = [
        {
            "kind": "cooldown",
            "failures": 2,
            "at": AT.isoformat(),
            "next_probe_at": (AT + delay * S).isoformat(),
        },
        {"kind": "probe", "at": (AT + wait * S).isoformat()},
    ]
    assert drill._cooldown_audit(log)["ok"] == ok


def test_secondary_timing_marks_archive_precision_and_earlier_source(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT + 4 * S

    monkeypatch.setattr(drill, "datetime", Clock)

    def read(*_):
        if _[-1] == 0:
            return (77, AT + 2 * S, None, None, None, packet(AT - 20 * S, src="youzi"))
        return (78, AT + 3 * S, None, None, None, packet(AT + S, src="youzi"))

    log = {}
    result = asyncio.run(
        drill._observe(AT.date().isoformat(), drill.YOUZI, ROSTER, AT, time.monotonic() + 4, log, read)
    )
    assert result is None
    assert log["qualified_receipt"]["time_basis"] == "archive_fetched_at"
    assert log["recovery_seconds"] == 3
    assert log["receipts"][0]["reason"] == "pre_restore_quotes"
    assert log["first_arrival_seconds"] == 2
    assert log["source_after_restore"]
    assert log["source_at"] == (AT + S).isoformat()
    assert log["received_at"] == (AT + 3 * S).isoformat()


def test_lone_new_tick_cannot_hide_old_source_clocks():
    rows = packet(AT - S)
    rows[0] = packet(count=1)[0]
    result = drill._assess(receipt(rows), drill.PRIMARY, AT, AT + 2 * S, ROSTER)
    assert result["fresh_n"] == 4500 and result["post_restore_n"] == 1
    assert not result["accepted"] and result["reason"] == "pre_restore_quotes"
