"""A longer qfq archive may omit a confirmed non-trading day."""
from datetime import date, datetime, timedelta
import json
import sqlite3

import pytest

from app.chart_feed import local_daily as daily
from app.services.data_evidence import SH


START = date(2024, 4, 1)
DAYS = [(START + timedelta(days=i)).isoformat() for i in range(37) if i % 7 < 5]
GAP = DAYS[12]
RECEIPT = '2024-05-10T18:00:00+08:00'
NOW = datetime(2024, 5, 13, 16, tzinfo=SH)


def bar(day):
    return dict(t=day, o=10, h=11, l=9, c=10, pc=10, a=1000, v=1, sf=0)


def versions(**changes):
    marker = dict(bar(GAP), h=10, l=10, a=0, v=0, sf=1)
    marker.update(changes)
    warehouse = [marker if d == GAP else bar(d) for d in DAYS[3:]]
    archive = [bar(d) for d in DAYS if d != GAP]
    return (warehouse, RECEIPT), archive


@pytest.mark.parametrize('changes', [
    {'sf': None}, {'sf': 0}, {'a': None}, {'a': 100}, {'v': 1},
    {'pc': 9}, {'pc': None}, {'h': 11},
])
def test_unconfirmed_marker_cannot_explain_an_omission(changes):
    source, bars = versions(**changes)
    assert not daily._archive_suspensions(source, bars, RECEIPT)


def test_overlap_is_checked_end_to_end_and_real_trades_take_precedence():
    source, archive = versions()
    assert daily._archive_suspensions(source, archive, RECEIPT) == {GAP}
    assert not daily._archive_suspensions(source, [bar(d) for d in DAYS], RECEIPT)
    assert daily._archive_suspensions(source, archive[:23], RECEIPT) == {GAP}  # 20 matches
    assert not daily._archive_suspensions(source, archive[:22], RECEIPT)  # 19 matches
    archive[6]['o'] += .01
    assert not daily._archive_suspensions(source, archive, RECEIPT)
    # An endpoint gap is not bracketed, even with 20+ matches.
    rows = [bar(d) for d in DAYS[:-1]] + [dict(source[0][9], t=DAYS[-1])]
    assert not daily._archive_suspensions((rows, RECEIPT), rows[:-1], RECEIPT)


@pytest.mark.parametrize('stamp', [None, '2024-01-01T10:00:00+08:00', '2999-01-01T10:00:00+08:00'])
def test_unverifiable_or_future_receipt_is_refused(stamp):
    source, archive = versions()
    assert not daily._archive_suspensions((source[0], stamp), archive, RECEIPT)
    assert not daily._archive_suspensions(source, archive, stamp)


@pytest.mark.parametrize('view', ['latest', 'signal', 'asof'])
async def test_only_retrospective_chart_can_confirm_archived_suspension(tmp_path, monkeypatch, view):
    source, archive = versions()
    monkeypatch.setattr(daily.daily_warehouse, 'ROOT', tmp_path)
    with sqlite3.connect(tmp_path / 'daily_unified.sqlite3') as db:
        db.execute('CREATE TABLE series(code, adjustment, fetched_at, payload)')
        db.execute('INSERT INTO series VALUES (?,?,?,?)', ('000555', 'f', RECEIPT, json.dumps(source[0])))
    db.close()

    async def calendar():
        return DAYS

    async def evidence(*_):
        return {}

    monkeypatch.setattr(daily, 'local_calendar', calendar)
    monkeypatch.setattr(daily, '_evidence', evidence)
    monkeypatch.setattr(daily, '_archive_csv', lambda *a, **k: (archive, RECEIPT))
    monkeypatch.setattr(daily, 'listing_evidence', lambda _: (DAYS[0], 'test'))
    monkeypatch.setattr(daily.signed_daily, 'read', lambda *_: None)
    body = await daily.local_daily('000555', '2024-05-08', 'day', view, NOW)
    assert body['source_kind'] == 'managed_history'
    assert body['items'] == archive
    assert body['coverage']['suspended'] == ([GAP] if view == 'latest' else [])
    assert body['gaps']['missing_days'] == ([] if view == 'latest' else [GAP])
