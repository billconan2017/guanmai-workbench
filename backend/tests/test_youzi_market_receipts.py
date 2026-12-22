"""Isolated Youzi fund receipts. No upstream or database I/O."""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.youzi import market


DAY = '2026-12-18'
MON = '2026-12-21'
read_archive = market._read_archive


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 21, 10, 0, tzinfo=tz)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(market, 'datetime', Clock)
    monkeypatch.setattr(market, '_read_archive', AsyncMock(return_value=None))
    monkeypatch.setattr(market, '_write_fund_archive', AsyncMock(return_value=True))
    monkeypatch.setattr(market, '_write_sector_fund_archive', AsyncMock(return_value=True))
    monkeypatch.setattr(market.youzi, 'call', AsyncMock())


def send(rows):
    market.youzi.call.return_value = dict(ok=True, data=rows)


def stock(code='000001', stamp=MON+' 09:30:00', value=10, day=MON):
    return dict(code=code, date=day, uptime=stamp, 主力净额=value)


def sector(code='885001.TI', stamp=DAY+' 21:56:04', value=4, day=DAY):
    return dict(code=code, date=day, update_time=stamp, 净额=value)


async def test_reject_monday_label_on_friday_money():
    send([stock(f'{i:06d}', DAY+' 16:28:07') for i in range(5579)])
    result = await market.fund_daily(MON, refresh=True)
    assert result['status'] == 'empty' and result['rows'] == []
    assert result['rejected'] == {'source_clock': 5579}
    market._write_fund_archive.assert_not_awaited()


async def test_concept_mixed_receipt_keeps_only_verified_rows():
    send([sector(f'{885000+i}.TI') for i in range(387)] +
         [sector('', DAY+' 16:28:00'), sector('886990.TI', '2026-12-19 12:27:02')])
    result = await market.sector_fund('concept', DAY, refresh=True)
    assert result['status'] == 'partial' and result['count'] == 387
    assert result['rejected'] == {'source_clock': 1, 'invalid_code': 1}
    kind, day, data = market._write_sector_fund_archive.await_args.args
    assert (kind, day) == ('concept', DAY)
    assert data['summary']['net_total'] == 387 * 4
    assert data['rows'] == result['rows']
    assert all(r['date'] == DAY and r['update_time'].startswith(DAY) for r in data['rows'])


async def test_stock_bad_clock_bad_date_and_duplicates():
    current = stock(value=20, stamp=MON+' 09:36:10')
    send([stock(), current, current, stock('000002', day=DAY), stock('000003', stamp=None),
          stock('000004', stamp='not-a-stamp'), stock('000005', stamp=MON+' 11:00:00'),
          stock('000006', value=float('inf')), stock('000007', day=None)])
    result = await market.fund_daily()
    assert result['count'] == 1 and result['summary']['main_net_total'] == 20
    assert result['rejected'] == {'source_clock': 3, 'wrong_day': 2, 'duplicate': 2, 'invalid_number': 1}
    market._write_fund_archive.assert_awaited_once()


@pytest.mark.parametrize('reversed_order', [True, False])
async def test_ambiguous_last_quote_not_selected_by_arrival_order(reversed_order):
    rows = [sector(), sector(value=-1), sector('885002.TI', value=0)]
    send(rows[::-1] if reversed_order else rows)
    out = await market.sector_fund('concept', DAY, refresh=True)
    assert [r['code'] for r in out['rows']] == ['885002']
    assert out['summary']['net_total'] == 0 and out['rejected']['conflict'] == 2


@pytest.mark.parametrize('bad', [
    [stock('000002')], [stock(stamp=MON+' 09:29:59')],
    [stock(value=1000)], [stock(value=None), stock('000002')],
])
async def test_no_replacement_of_a_better_archive(bad):
    old = market.normalize_fund_daily([stock()])
    market._read_archive.return_value = dict(rows=old, fetched_at=MON+'T09:31:00+08:00')
    send(bad)
    out = await market.fund_daily(MON, refresh=True)
    assert out['cached'] and out['status'] == 'partial' and out['rows'] == old
    assert out['fetched_at'] == MON+'T09:31:00+08:00'
    market._write_fund_archive.assert_not_awaited()


async def test_idempotent_no_change_then_newer_update():
    market._read_archive.return_value = dict(rows=market.normalize_fund_daily([stock()]))
    send([stock()])
    assert (await market.fund_daily())['cached']
    market._write_fund_archive.assert_not_awaited()
    send([stock(stamp=MON+' 09:31:00', value=-2)])
    assert (await market.fund_daily())['summary']['main_net_total'] == -2
    market._write_fund_archive.assert_awaited_once()


async def test_storage_failure_is_not_a_success():
    send([sector()])
    market._read_archive.return_value = {'unavailable': True}
    assert (await market.sector_fund())['status'] == 'partial'
    market._write_sector_fund_archive.assert_not_awaited()
    market._read_archive.return_value = None
    market._write_sector_fund_archive.return_value = False
    assert (await market.sector_fund())['status'] == 'partial'


async def test_no_unverified_latest_date_or_bad_date_crash():
    send([sector(day=None)])
    assert (await market.sector_fund())['status'] == 'empty'
    market._write_sector_fund_archive.assert_not_awaited()


async def test_source_day_in_shanghai_time_and_zero_flow():
    send([sector(day='2026-12-17T16:00:00Z', stamp='2026-12-17T17:13:19Z', value=0)])
    out = await market.sector_fund('industry', DAY, refresh=True)
    assert out['count'] == 1 and out['summary']['net_total'] == 0
    assert out['rows'][0]['date'] == DAY and out['rows'][0]['update_time'] == '2026-12-17T17:13:19Z'


async def test_old_archive_read_rechecks_rows_without_mutation(monkeypatch):
    from app import database
    from app.youzi import local_panels
    rows = market.normalize_fund_daily([
        stock(day=DAY, stamp=DAY+' 15:02:04'),
        stock(day=DAY, stamp=DAY+' 15:02:04'),
        stock('000002', day=DAY, stamp='2026-12-17 15:00:00'),
        stock('000003', day=MON, stamp=DAY+' 15:00:00'),
    ])
    fetched = datetime(2026, 12, 18, 18, 32, tzinfo=market.SH)
    payload = dict(rows=rows, source_date=DAY, summary={'main_net_total': 1000})
    query = MagicMock()
    query.mappings.return_value.first.return_value = dict(status='ready', payload=payload, fetched_at=fetched)
    engine = MagicMock()
    connection = engine.connect.return_value.__aenter__.return_value
    connection.execute = AsyncMock(return_value=query)
    monkeypatch.setattr(database, 'engine', engine)
    monkeypatch.setattr(market, '_read_archive', read_archive)
    result = await local_panels.fund_daily(DAY)
    assert result['count'] == 1 and result['summary']['main_net_total'] == 10
    assert result['fetched_at'] == fetched.isoformat()
    assert len(rows) == 4 and payload['summary']['main_net_total'] == 1000
    market.youzi.call.assert_not_awaited()
    market._write_fund_archive.assert_not_awaited()


async def test_malformed_rows_are_quarantined():
    send([stock(), stock('bad'), stock(''), None])
    out = await market.fund_daily()
    assert out['count'] == 1 and out['rejected'] == {'invalid_code': 3}
