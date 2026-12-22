import csv
from datetime import date, timedelta
import json

import pytest

from check_live_sampling import (
    MINUTE, attempt_summary, cutoff_for, first_arrivals, instant, roster, save, summarize, validate_sample,
)

DAY = date(2026, 12, 11)
START = instant(DAY, 9, 30)
END = START + 5 * MINUTE
CODE = "000001"


def test_sample_identity_is_mandatory():
    sample = [f"{i:06}" for i in range(100)]
    assert validate_sample(sample) == sample
    for invalid in [sample[:99], sample[1:] + [sample[1]], sample[:99] + [1], dict.fromkeys(sample)]:
        with pytest.raises(ValueError):
            validate_sample(invalid)


def test_cutoff_rejects_lookahead_and_naive_format():
    assert cutoff_for(DAY, "09:35", END) == END
    assert cutoff_for(DAY, "09:34:59", END) == END - timedelta(seconds=1)
    for invalid in ("09:35:01", "9:35", "09:35+01:00", "25:00"):
        with pytest.raises(ValueError):
            cutoff_for(DAY, invalid, END)


def test_one_vote_per_minute_as_received_excludes_bad_rows():
    t = START
    rows = [
        (CODE, t, t, t+MINUTE, "ok", "ok"),
        (CODE, t, t, t+2*MINUTE, "ok", "ok"),
        (CODE, t, t+MINUTE, t, "ok", "ok"),
        (CODE, t+MINUTE, t+MINUTE, END, "repeat", "ok"),
        (CODE, t+2*MINUTE, t+2*MINUTE, END, "ok", "failed"),
        (CODE, t+3*MINUTE, t+3*MINUTE, END, "backfill", "ok"),
        (CODE, t+4*MINUTE, t+4*MINUTE, END+MINUTE, "ok", "ok"),
        (CODE, t+4*MINUTE, t+4*MINUTE, END, "ok", "repeat"),
        (CODE, t+4*MINUTE, t+3*MINUTE, END, "ok", "ok"),
    ]
    for sequence in (rows, list(reversed(rows))):
        assert first_arrivals(sequence, END) == {(CODE, t): t+MINUTE}


def test_partial_session_mature_denominators_and_earliest_receipt(tmp_path):
    until = END + timedelta(seconds=30)
    times = {(CODE, START+i*MINUTE): END for i in range(3)}
    times[CODE, START + 3*MINUTE] = until
    times[CODE, START + 4*MINUTE] = until + timedelta(seconds=1)
    data, rows = summarize([CODE], until, times, {}, {}, {CODE})
    assert (data["closed_buckets_per_code"], data["complete"]["count"]) == (1, 1)
    lag = data["complete_by_delay_seconds"]
    assert [lag[str(d)]["count"] for d in (0, 15, 30, 120)] == [0, 0, 1, 0]
    assert [lag[str(d)]["denominator"] for d in (0, 15, 30, 120)] == [1, 1, 1, 0]
    assert lag["120"]["ratio"] is None
    assert rows[0]["missing"] == "09:34"
    path = save(tmp_path, dict(day=str(DAY), as_of=until.isoformat(), **data), rows)
    assert json.loads(path.read_text())["complete"]["ratio"] == 1
    with path.with_suffix(".csv").open(encoding="utf-8-sig") as stream:
        row = next(csv.DictReader(stream))
        assert row["code"] == CODE and row["sampled_120s"] == ""


def test_count_only_elapsed_minutes_and_closed_buckets():
    stats, rows = summarize([CODE], END-MINUTE, {}, {}, {}, {CODE})
    assert not rows and stats["complete"]["ratio"] is None and stats["elapsed_minutes"] == 4
    stats, rows = summarize([CODE], instant(DAY, 13, 4), {}, {}, {}, {CODE})
    assert stats["elapsed_minutes"] == 124 and len(rows) == 24
    stats, rows = summarize([CODE], instant(DAY, 15), {}, {}, {}, {CODE})
    assert len(rows) == 48 and stats["elapsed_minutes"] == 240
    assert rows[23]["end"] == "11:30" and rows[24]["start"] == "13:00"
    assert stats["complete_by_delay_seconds"]["0"]["denominator"] == 48
    assert stats["complete_by_delay_seconds"]["15"]["denominator"] == 47


def test_storage_fill_is_distinct_from_raw_and_coverage():
    stored = {(CODE, START): "repeat", (CODE, START+MINUTE): "backfill"}
    stats, rows = summarize([CODE], END, {}, stored, {START: 5000, START+MINUTE: 4999}, {CODE})
    assert stats["market_minutes_5000"]["count"] == 1
    assert stats["storage_quality"] == {"repeat": 1, "backfill": 1, "missing": 3}
    assert stats["missing_minutes"] == {"market_under_5000": 4, "market_at_least_5000": 1, "outside_roster": 0}
    assert rows[0]["sampled"] == 0 and rows[0]["market_5000_minutes"] == 1


def test_dated_roster_required_and_no_replacement_codes():
    assert roster(dict(items=[{"dm": "000001.SZ"}, {"code": "bad"}, {"thsCode": "601288"}])) == {CODE, "601288"}
    points = {(CODE, START+i*MINUTE): END for i in range(5)}
    stats, rows = summarize([CODE], END, points, {}, {}, set())
    assert stats["market_minutes_5000"] is None and stats["outside_roster"] == [CODE]
    assert not rows[0]["complete"] and rows[0]["market_5000_minutes"] is None
    assert stats["complete"]["denominator"] == 1


def test_attempt_clock_excludes_lunch_and_not_yet_received():
    lunch = instant(DAY, 11, 30)
    attempts = [
        (START, END, "ok", None, None),
        (None, END, "ok", None, 0),
        (lunch-MINUTE, lunch+MINUTE, "failed", "502", 0),
        (lunch, lunch, "failed", "network_error", 0),
        (instant(DAY, 13), instant(DAY, 13, 1), "ok", None, 0),
    ]
    assert attempt_summary(attempts, instant(DAY, 13)) == {
        "total": 2, "quality": {"ok": 1, "failed": 1}, "error_codes": {"502": 1}, "pending_index": 1}
