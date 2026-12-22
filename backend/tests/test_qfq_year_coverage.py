import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import audit_qfq_year as audit


def test_year_coverage_excludes_only_known_prelisting_dates(monkeypatch):
    days = ['2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10']
    monkeypatch.setattr(audit, 'listed_at', lambda c: '2026-12-08' if c == '920001' else None)
    dates = {'2026-12-08', '2026-12-10'}
    bj = audit.sample_status('920001', dates, days)
    assert (bj['expected'], bj['actual'], bj['missing_price_days']) == (3, 2, ['2026-12-09'])
    unknown = audit.sample_status('000002', dates, days)
    assert unknown['expected'] == 4 and unknown['missing_price_days'] == [days[0], days[2]]


def test_coverage_uses_each_dates_own_roster_and_empty_holdings():
    bars = {'000001', '000003'}
    assert audit.coverage({'000001', '000002'}, bars) == dict(matched=1, denominator=2, missing_codes=['000002'])
    assert audit.coverage({'000003'}, bars)['matched'] == 1
    assert audit.coverage([], bars) == dict(matched=0, denominator=0, missing_codes=[])
