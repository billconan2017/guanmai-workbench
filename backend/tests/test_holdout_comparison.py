"""Synthetic receipts only. No historical strategy, production DB or live gateway."""
from datetime import date
import json

import pytest

from app.services import holdout_comparison as study

DAYS = ["2026-12-31", "2027-01-04", "2027-01-05"]
DAY = date.fromisoformat(DAYS[-1])
AS_OF = study.timestamp(DAYS[-1] + "T23:59:59+08:00")


def at(index, hm):
    return f"{DAYS[index]}T{hm}:00+08:00"


def gate():
    rows = []
    for day in DAYS:
        values = dict(a=dict(with_rows=240, denominator=240),
                      a2=dict(new_minutes=165, denominator=240),
                      b=dict(passing_codes=20, denominator=20, min_complete=47, buckets_per_day=48),
                      c=dict(minutes_5000=228, denominator=240, pct_full_day=95),
                      d=dict(source="live_provider", cooldown_window_seconds=180,
                             upstream_calls_during_cooldown=0, recovery_seconds=30, recovery_fresh_n=5100,
                             remote_recovery_verified=True, checks=dict(page_nonblank=True, banner_and_lag=True,
                                                                       cooldown_calls_le_1=True, recovery_60s_4500=True)),
                      e=dict(target=day, daily_verified=5500, denominator=5500, verified_views=20, candidate_views_tested=20))
        rows.append(dict(day=day, as_of=day + "T15:00:00+08:00", closed=True, elapsed_minutes=240,
                         checks={k: dict(v, **{"pass": True}) for k, v in values.items()}, **{"pass": True}))
    return dict(anchor=DAYS[-1], as_of=at(2, "16:30"), days=rows, passing_days=3, three_days_pass=True)


def curve(version, values):
    return dict(version=version, complete=True, curve=[
        dict(day=DAYS[i], decision_at=at(i, "09:40"), business_time=at(i, "09:35"),
             first_available_at=at(i, "09:36"), evidence_kind="receipt", origin="collector",
             close_received_at=at(i, "15:02"), close_kind="receipt", close_origin="pg_evidence",
             nav=nav) for i, nav in enumerate(values)])


def sample():
    return dict(mode="strict", as_of=at(2, "17:00"), data_version="d1", universe_version="u1", cost_version="f1",
                initial_cash=10000, training_through="2026-12-30", frozen_at="2026-12-30T16:00:00+08:00",
                start=DAYS[0], end=DAYS[-1], baseline=curve("first", [9000, 9900, 9800]),
                candidate=curve("second", [11000, 9900, 10600]))


def closed(pnl):
    return [dict(code=f"00000{i}", entry_at=at(0, "09:41"), exit_at=at(2, f"10:0{i}"),
                 evidence_kind="receipt", origin="collector", received_at=at(2, "10:10"), net_pnl_yuan=v)
            for i, v in enumerate(pnl, 1)]


@pytest.fixture
def evaluate(monkeypatch, tmp_path):
    document = gate()
    monkeypatch.setattr(study, 'report_view', lambda day: document)
    path = tmp_path / 'sample.json'

    def run(data, *, cutoff=AS_OF):
        if data is not None:
            path.write_text(json.dumps(data))
        return study._evaluate(DAY, cutoff, DAYS, path)
    return document, run


def test_paired_net_drawdown_and_full_calendar(evaluate):
    _, run = evaluate
    assert run(None)["status"] == "missing"
    result = run(sample())
    assert result["status"] == "ready" and not result["automatic_activation"]
    assert result["as_of"] == at(2, "17:00")
    metrics = result["metrics"]
    assert metrics["sample_count"] == 3 and metrics["delta_net_pp"] == 8
    assert metrics["baseline"]["net_return_pct"] == -2 and metrics["candidate"]["net_return_pct"] == 6
    assert metrics["candidate"]["max_drawdown_pct"] == metrics["baseline"]["max_drawdown_pct"] == 10
    assert metrics["candidate"]["profitable_month_pct"] == 50
    assert metrics["candidate"]["trade_count"] is None
    assert metrics["candidate"]["win_rate_pct"] is None
    data = sample()
    data["candidate"]["curve"][-1]["nav"] = 8800
    metrics = run(data)["metrics"]
    assert metrics["delta_net_pp"] == -10 and metrics["delta_drawdown_pp"] == 10


def test_no_metrics_or_file_access_until_three_days_pass(monkeypatch):
    doc = gate()
    doc["days"][1]["checks"]["c"]["minutes_5000"] = 227
    monkeypatch.setattr(study, 'report_view', lambda day: doc)
    result = study._evaluate(DAY, AS_OF, DAYS, None)
    assert not result["metrics"] and result["status"] == "frozen" and result["passing_days"] == 2
    assert result["failed"] == ["真实全市场覆盖"]
    assert study._evaluate(DAY, AS_OF, DAYS[:-1], None)["status"] == "frozen"


@pytest.mark.parametrize('field,value', [
    ('mode', 'post_hoc'), ('as_of', None), ('as_of', at(2, '17:00')[:-6]),
    ('as_of', at(2, "15:20")), ('training_through', DAYS[0]), ('frozen_at', at(0, "10:30")),
    ('start', DAYS[1]), ('end', "2027-01-06")
])
def test_boundary_and_required_explicit_as_of(evaluate, field, value):
    _, run = evaluate
    data = sample()
    data[field] = value
    result = run(data)
    assert result["status"] == "invalid" and not result["metrics"] and result["blockers"]


@pytest.mark.parametrize('field,value', [
    ('day', DAYS[-1]), ('business_time', at(0, '09:41')), ('first_available_at', at(0, '09:42')),
    ('origin', 'netdisk_zip'), ('evidence_kind', 'import_time'), ('close_kind', 'archive_mtime'),
    ('close_received_at', at(0, '14:59')), ('close_received_at', at(2, '17:01')),
    ('nav', float('nan')), ('nav', False), ('nav', -1)
])
def test_no_lookahead_or_invalid_pair(evaluate, field, value):
    _, run = evaluate
    data = sample()
    data['candidate']['curve'][0][field] = value
    assert run(data)['status'] == 'invalid'


def test_skip_and_late_receipt_refused(evaluate):
    _, run = evaluate
    assert run(sample(), cutoff=study.timestamp(at(2, '16:50')))['status'] == 'invalid'
    data = sample()
    data['candidate']['curve'].pop(1)
    data['baseline']['curve'].pop(1)
    assert run(data)['status'] == 'invalid'


def test_paired_exit_metrics_and_failure_paths(evaluate):
    _, run = evaluate
    data = sample()
    data['baseline']['trades'] = closed([-300, -100, 200])
    data['candidate']['trades'] = closed([900, -100, -200])
    metrics = run(data)['metrics']['candidate']
    assert metrics['expectancy_yuan'] == 200 and metrics['max_loss_streak'] == 2
    assert metrics['payoff_ratio'] == 6 and metrics['trade_count'] == 3 and metrics['win_rate_pct'] == 33.3333
    for key, bad in (('exit_at', at(0, '14:40')), ('received_at', at(2, '18:00')),
                     ('net_pnl_yuan', 1000), ('code', '900123')):
        data['candidate']['trades'] = closed([900, -100, -200])
        data['candidate']['trades'][0][key] = bad
        assert run(data)['status'] == 'invalid'


async def test_service_handles_missing_calendar_and_anchored_day(monkeypatch, tmp_path):
    async def unavailable():
        raise OSError()
    monkeypatch.setattr(study, "stored_calendar", unavailable)
    monkeypatch.setenv('GUANMAI_GATE_ROOT', str(tmp_path))
    result = await study.comparison("2026-12-11")
    assert result['status'] == 'frozen' and result['metrics'] is None and result['required_days'] == 3
    assert result['day'] == "2026-12-11" and result['as_of'].startswith("2026-12-11T")


def test_green_anchor_does_not_certify_older_unverified_dates(monkeypatch, tmp_path):
    old = '2026-12-30'
    data = dict(sample(), training_through="2026-12-29", frozen_at="2026-12-29T16:00:00+08:00", start=old)
    for key in ("baseline", "candidate"):
        series = data[key]["curve"]
        earlier = json.loads(json.dumps(series[0]).replace(DAYS[0], old))
        series.insert(0, earlier)
    path = tmp_path / 'sample.json'
    path.write_text(json.dumps(data))
    monkeypatch.setattr(study, "report_view", lambda day: gate() if day == DAY else {})
    result = study._evaluate(DAY, AS_OF, [old, *DAYS], path)
    assert result["status"] == "invalid" and result["metrics"] is None
    assert "收盘凭据" in result["blockers"][0]
