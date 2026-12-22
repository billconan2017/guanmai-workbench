from datetime import date

import pytest

from research_readiness import check, timestamp


DAYS = ["2026-12-11", "2026-12-14", "2026-12-15"]
AS_OF = timestamp("2026-12-15T23:59:59+08:00")


def published():
    rows = []
    for day in DAYS:
        metrics = {
            "a": dict(with_rows=238, denominator=240),
            "a2": dict(new_minutes=120, denominator=240),
            "b": dict(passing_codes=10, denominator=10, min_complete=46, buckets_per_day=48),
            "c": dict(minutes_5000=228, denominator=240, pct_full_day=95),
            "d": dict(source="live_provider", cooldown_window_seconds=180,
                      upstream_calls_during_cooldown=0, recovery_seconds=60, recovery_fresh_n=4500,
                      remote_recovery_verified=True, checks=dict(page_nonblank=True, banner_and_lag=True,
                                                               cooldown_calls_le_1=True, recovery_60s_4500=True)),
            "e": dict(target=day, daily_verified=5500, denominator=5500, verified_views=10,
                      candidate_views_tested=10),
        }
        rows.append({"day": day, "as_of": day + "T15:00:00+08:00", "closed": True, "pass": True,
                     "elapsed_minutes": 240, "checks": {k: {**v, "pass": True} for k, v in metrics.items()}})
    return dict(anchor=DAYS[-1], as_of="2026-12-15T23:45:00+08:00", passing_days=3,
                three_days_pass=True, days=rows)


def evaluate(report, calendar=DAYS):
    return check(report, calendar, date.fromisoformat(DAYS[-1]), AS_OF)


def test_friday_monday_tuesday_are_consecutive_exchange_days():
    assert not evaluate(published())["frozen"]
    assert evaluate(published(), [])["frozen"]
    assert evaluate(published(), ["2026-12-10", *DAYS[1:]])["frozen"]


def test_missing_or_future_receipt_cannot_enable_research():
    assert evaluate({})["frozen"]
    report = published()
    report["as_of"] = "2026-12-16T00:00:00+08:00"
    result = evaluate(report)
    assert result["frozen"] and result["days"] == []


def test_missing_a2_and_unsealed_session_are_explicit():
    report = published()
    del report["days"][0]["checks"]["a2"]
    report["days"][1]["closed"] = False
    result = evaluate(report)
    assert result["frozen"] and result["passing_days"] == 1
    assert result["days"][0]["missing"] == ["a2"]
    assert result["days"][1]["missing"] == ["完整收盘记录"]


@pytest.mark.parametrize("key,field,bad", [
    ("a", "with_rows", 237), ("a2", "new_minutes", 119), ("b", "min_complete", 45),
    ("c", "minutes_5000", 227), ("d", "upstream_calls_during_cooldown", 1),
    ("e", "verified_views", 9),
])
def test_actual_observations_override_an_inconsistent_pass_flag(key, field, bad):
    report = published()
    report["days"][2]["checks"][key][field] = bad
    result = evaluate(report)
    assert result["frozen"] and result["days"][2]["failed"] == [key]
