"""Observation dates must come from source evidence, even across sessions."""
import pytest

from app.services.interface_audit import enrich_report, inspect_response, observation_dates


@pytest.mark.parametrize("api", ["anomaly_all_history", "anomaly_stock_history"])
def test_anomaly_uses_source_date_id_instead_of_market_clock(api):
    rows = [{"time": "145427", "dateId": "2026-12-10", "code": "600000"},
            {"time": 100014, "dateId": 20261210, "code": "600001"}]
    result = inspect_response(api, {"ok": True, "data": rows}, "2026-12-11")
    assert result["first_date"] == result["last_date"] == "2026-12-10"
    assert result["date_check"] == "other_dates"
    assert result["rows_or_keys"] == 2


def test_multiple_days_are_kept_without_synthesizing_intervening_dates():
    rows = [{"time": "145427", "dateId": "2026-12-14", "code": "600000"},
            {"time": "145427", "dateId": "20261211", "code": "600001", "date": "2026-12-12"},
            {"time": "100014", "dateId": "2026-12-11", "code": "600002"}]
    assert observation_dates("anomaly_all_history", rows) == ["2026-12-11", "2026-12-14"]
    result = inspect_response("anomaly_all_history", {"ok": True, "data": rows}, "2026-12-12")
    assert result["date_check"] == "other_dates"


@pytest.mark.parametrize("row", [
    {"time": "145427"}, {"time": 145427, "dateId": 100014},
    {"time": "14:54:27", "dateId": "2026-02-29"},
    {"time": "145427", "dateId": None, "date": "2026-12-11"},
])
def test_no_day_is_inferred_from_an_undated_clock_or_receipt(row):
    result = inspect_response("anomaly_all_history",
                              {"ok": True, "data": [dict(row, code="600000")]}, "2026-12-11")
    assert result["first_date"] is None and result["last_date"] is None
    assert result["date_check"] == "unverified"


@pytest.mark.parametrize(("api", "row"), [
    ("market_tick_today", {"d": "20261211", "t": 145427}),
    ("finance_income_statement", {"plrq": "2026-12-11", "date": "2026-09-30"}),
    ("lhb_daily", {"endDate": "2026-12-11"}),
    ("market_quote", {"t": "20261211145427"}),
    ("auction_morning_grab_amount", {"time": "2026-12-11 09:25:00"}),
    ("anomaly_all_history", {"time": "2026-12-11T10:01:00+08:00"}),
    ("basic_trade_calendar", {"value": 20261211}),
])
def test_supported_timestamp_variants_are_preserved(api, row):
    assert observation_dates(api, [row]) == ["2026-12-11"]


def test_bad_historical_audit_dates_not_relabelled_or_written_back():
    bad = {"api":"anomaly_all_history", "status":"ready", "first_date":"1000-01-04",
           "last_date":"1454-02-07", "date_check":"other_dates"}
    valid = dict(bad, first_date="2026-12-10", last_date="2026-12-11")
    repaired, kept = enrich_report({"items":[bad, valid]}, {"endpoints":{}})["items"]
    assert repaired["first_date"] is repaired["last_date"] is None
    assert repaired["date_check"] == "unverified" and repaired["status"] == "ready"
    assert bad["last_date"] == "1454-02-07"
    assert kept["last_date"] == valid["last_date"] and kept["date_check"] == "other_dates"
