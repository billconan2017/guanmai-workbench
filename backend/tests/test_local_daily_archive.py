"""Interior archive prefix may join a verified snapshot; unproven tails may not."""
import asyncio
import csv
import json
from datetime import date, datetime, timedelta

from app.chart_feed import local_daily
from app.services import daily_warehouse as daily
from app.services import daily_warehouse


def days(count, last='2026-12-10'):
    end, out = date.fromisoformat(last), []
    while len(out) < count:
        if end.weekday() < 5:
            out.append(end.isoformat())
        end -= timedelta(days=1)
    return out[::-1]


def bar(day, price=10.0):
    return dict(t=day, o=price, h=price + .5, l=price - .5, c=price, v=10.0, a=price * 1000)


def test_bj_placeholders_need_trade_and_independent_listing_evidence():
    day = '2026-04-08'
    flat = dict(t='2026-03-25', o=9, h=9, l=9, c=9, v=0, a=0)
    bars = [flat, {**flat, 't':'2026-03-26', 'sf':1}, bar(day)]
    def displayed(rows=bars, view='latest', source='basic_ipo_calendar', recorded=None, code='920011'):
        return local_daily._listed_chart_bars(code, rows, view, day, source, recorded)
    assert displayed() == displayed(source='local_exchange_stock_master') == [bar(day)]
    assert len(bars) == 3
    assert displayed(view='signal') is bars
    assert displayed(source=None) is bars
    assert displayed(recorded='2026-03-25') is bars
    assert displayed(code='000001') is bars
    for conflict in ({'v':1}, {'a':1}, {'v':None}, {'h':10}, {'a':None}):
        altered = [{**flat, **conflict}, *bars[1:]]
        assert displayed(altered) is altered
    for invalid in (bars[:-1], [flat, bar('2026-04-09')], [flat, {**bar(day), 'v':0}]):
        assert displayed(invalid) is invalid


def archive(root, code, bars, header_extra=''):
    path = root / code / f'{code}_daily_qfq.csv'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['日期', '股票代码', '开盘', '最高', '最低', '收盘', '成交量', '成交额', '涨跌额'])
        for b in bars:
            writer.writerow([b['t'], code, b['o'], b['h'], b['l'], b['c'], b['v'], b['a'], 0])
    return path


def warehouse(tmp_path, code, covered, revision, *, verified=None):
    (tmp_path / 'daily_unified.sqlite3').unlink(missing_ok=True)
    verified = sorted(covered) if verified is None else sorted(verified)
    with daily.connect() as db, db:
        db.execute('INSERT OR REPLACE INTO series VALUES(?,?,?,?,?)',
                   (code, 'f', '2026-12-10T16:00:00+08:00', 'kline_history',
                    json.dumps([bar(d, 20.0) for d in revision])))
        detail = dict(status='complete', expected=len(covered), present=len(verified),
                      present_dates=[d for d in verified if d < revision[0]],
                      suspended=sorted({d for d in covered} - set(revision)), missing=[], storage='single_qfq_revision')
        db.execute('INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?)',
                   (covered[0], covered[-1], code, 'complete', json.dumps(detail), '2026-07-17T12:00:00+08:00'))


def test_verified_interior_prefix_joins_and_weekend_rows_are_dropped(tmp_path, monkeypatch):
    code = '000001'
    # The archive keeps an earlier revision ending in 2024; the snapshot covers 2026.
    covered = days(4493, last='2024-12-31')
    revision = days(552)
    # _confirmed_prefix reads daily_warehouse.ROOT directly, so patch that module.
    monkeypatch.setattr(daily_warehouse, 'ROOT', tmp_path)
    monkeypatch.setenv('GUANMAI_DAILY_CSV_ROOT', str(tmp_path / 'csv'))
    warehouse(tmp_path, code, covered, days(552, last='2026-12-10'))
    primary = ([bar(d, 20.0) for d in days(552, last='2026-12-10')], '2026-12-10T16:00:00+08:00')
    # The archive must overlap the snapshot on identical prices, and its stale
    # tail is dropped at the anchor.
    old = covered[:4448] + [b['t'] for b in primary[0][:1]] + [d for d in covered if d > primary[0][0]['t']]
    archive(tmp_path / 'csv', code, [bar(d, 20.0) for d in sorted(old)])
    confirmed = local_daily._confirmed_prefix(code, primary)
    assert confirmed is not None and confirmed[1]
    found = local_daily._archive_csv(code, '2026-12-10', primary, extended=True, confirmed=confirmed)
    assert found is not None
    kept = {r['t'] for r in found[0]}
    assert found[0][0]['t'] == old[0] and found[0][-1]['t'] == old[-1]
    # The stale tail after the snapshot is dropped; earlier verified rows stay.
    assert kept <= set(covered) and found[0][-1]['t'] == covered[-1]
    assert found[0][-1]['t'] != primary[0][-1]['t']


def test_unconfirmed_archive_revision_is_still_refused(tmp_path, monkeypatch):
    code = '000001'
    covered = days(4493, last='2024-12-31')
    revision = days(552, last='2026-12-10')
    primary = ([bar(d, 20.0) for d in revision], '2026-12-10T16:00:00+08:00')
    monkeypatch.setattr(daily_warehouse, 'ROOT', tmp_path)
    monkeypatch.setenv('GUANMAI_DAILY_CSV_ROOT', str(tmp_path / 'csv'))
    warehouse(tmp_path, code, covered, revision)
    assert local_daily._archive_csv(code, '2026-12-10', primary, extended=True) is None
    # A verified interior still refuses a different vintage: the overlap never
    # reaches the anchor, so the copy cannot be joined into the snapshot.
    anchor = primary[0][0]['t']
    archive(tmp_path / 'csv', code, [bar(d, 5.0) for d in covered if d < anchor])
    confirmed = (anchor, frozenset(d for d in covered if d < anchor))
    assert local_daily._archive_csv(code, '2026-12-10', primary, extended=True,
                                    confirmed=confirmed) is None


def test_confirmed_prefix_requires_complete_checks(tmp_path, monkeypatch):
    code = '600198'
    covered = days(526)
    monkeypatch.setattr(daily_warehouse, 'ROOT', tmp_path)
    warehouse(tmp_path, code, covered, covered[-12:])
    with daily.connect() as db, db:
        db.execute("UPDATE checks SET detail=?", (json.dumps(dict(status='partial', present=len(covered)-12, present_dates=sorted(covered[:-12]))),))
    primary = ([bar(d) for d in covered[-12:]], 'x')
    prefix = local_daily._confirmed_prefix(code, primary)
    assert prefix is not None and prefix[1] == frozenset()


def test_calendar_drops_weekend_filler_rows(tmp_path, monkeypatch):
    """Archived CSVs can carry weekend filler rows; the calendar is authoritative."""
    code = '000001'
    # No warehouse snapshot and no confirm boundary: the CSV is the only source,
    # so nothing upstream of local_daily can drop the filler rows.
    covered = days(300, last='2024-12-31')
    weekend = ['2023-03-04', '2023-03-11', '2023-03-18']
    assert not set(weekend) & set(covered)
    monkeypatch.setattr(daily_warehouse, 'ROOT', tmp_path / 'warehouse')
    monkeypatch.setenv('GUANMAI_DAILY_CSV_ROOT', str(tmp_path / 'csv'))
    monkeypatch.setenv('GUANMAI_CHART_ROOT', str(tmp_path / 'chart'))
    archive(tmp_path / 'csv', code, [bar(d, 10.0) for d in sorted([*covered, *weekend])])

    async def calendar():
        return tuple(covered)

    async def no_archive(*args):
        return None, None

    async def no_evidence(*args):
        return {}

    async def no_fallback(*args, **kwargs):
        return None

    monkeypatch.setattr(local_daily, 'local_calendar', calendar)
    monkeypatch.setattr(local_daily, '_archived_daily', no_archive)
    monkeypatch.setattr(local_daily, '_evidence', no_evidence)
    monkeypatch.setattr(local_daily, '_render_fallback', no_fallback)

    body = asyncio.run(local_daily.local_daily(code, '2024-12-31', 'day', 'full',
                                               datetime(2024, 12, 31, 16, 0)))
    assert body is not None
    kept = [b['t'] for b in body['items']]
    assert not set(kept) & set(weekend)
    assert kept and all(date.fromisoformat(d).weekday() < 5 for d in kept)



def test_legacy_count_only_checks_never_certify_a_prefix(tmp_path, monkeypatch):
    code = '600198'
    covered = days(526)
    monkeypatch.setattr(daily_warehouse, 'ROOT', tmp_path)
    warehouse(tmp_path, code, covered, covered[-12:])
    with daily.connect() as db, db:
        # Production rows written before dated proof only carry an int count.
        db.execute("UPDATE checks SET detail=?", (json.dumps(dict(status='complete', present=514, expected=526)),))
    primary = ([bar(d) for d in covered[-12:]], 'x')
    prefix = local_daily._confirmed_prefix(code, primary)
    assert prefix is not None and prefix[1] == frozenset()
