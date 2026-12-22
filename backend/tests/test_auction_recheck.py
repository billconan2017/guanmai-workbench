"""Local-only audit. All sources and the collector clock are fixtures."""
from copy import deepcopy
from datetime import datetime

import pytest

from app.services import auction_poll as poll, auction_recheck as audit

DAY, PREV = '2026-12-21', '2026-12-18'


def at(hms, day=DAY):
    return datetime.fromisoformat(f'{day}T{hms}+08:00')


def fixtures():
    stopped = dict(codes=['000001', '600002'], started_at=at('09:15'), stopped_at=at('09:25:04'),
                   final_verification={'state': 'evidence_missing'})
    panel = dict(source='fuyao', pool='auction_poll', day=DAY, day_basis='session_final',
                 provider_at=at('09:26:04'), received_at=at('09:26:05'),
                 data_status='final', auction_phase='matched',
                 items=[dict(code=k, auction_price=12.3) for k in stopped['codes']])
    rows = [dict(code=k, price=12.3, uptime=at('09:25:30')) for k in stopped['codes']]
    return stopped, [dict(fetched_at=at('09:26:27'), payload=dict(rows=rows))], panel


def test_receipt_cutoff_and_immutable_first_result():
    args = fixtures()
    before = deepcopy(args)
    assert audit.compare_finals(DAY, at('09:25:05'), *args)['receipts'] == {}
    early = audit.compare_finals(DAY, at('09:26:15'), *args)
    assert early['checked'] == 0 and set(early['receipts']) == {'fuyao'}
    final = audit.compare_finals(DAY, at('09:26:30'), *args)
    assert final['state'] == 'verified' and final['matched'] == final['checked'] == 2
    assert final['original_state'] == 'evidence_missing' and args == before


@pytest.mark.parametrize('change', [
    dict(day=PREV), dict(pool='benchmark'), dict(auction_phase='live'),
    dict(data_status='pending'), dict(provider_at=at('09:26:04', PREV)),
    dict(provider_at=at('09:24:59')), dict(provider_at=at('09:26:08')),
    dict(received_at=at('09:29:30')), dict(day_basis='session_live'),
])
def test_no_previous_stale_ordinary_or_benchmark_price(change):
    a, y, p = fixtures()
    assert audit.compare_finals(DAY, at('10:30'), a, y, {**p, **change})['checked'] == 0


def test_missing_and_price_conflicts_are_not_matches():
    a, y, p = fixtures()
    first, second = y[0]['payload']['rows']
    second['price'] = 13
    assert audit.compare_finals(DAY, at('09:27'), a, y, p)['state'] == 'conflict'
    first['uptime'] = at('09:25:30', PREV)
    result = audit.compare_finals(DAY, at('09:27'), a, y, p)
    assert (result['state'], result['checked'], result['matched']) == ('partial', 1, 0)
    assert result['absent'] == [dict(code='000001', missing=['youzi'])]
    p['items'].append(dict(code='600002', auction_price=13))
    assert audit.compare_finals(DAY, at('09:27'), a, y, p)['checked'] == 0


def test_previous_session_receipts_only_do_not_trade_or_replace():
    first = dict(dm='600001', p=10, cje=2e8)
    rows = [
        dict(api='stockpool_limit_up', status='ready', fetched_at=at('17:29', PREV),
             payload=[first, dict(first, dm='600002')]),
        dict(api='stockpool_strong', status='ready', fetched_at=at('17:30', PREV), payload=[first]),
        dict(api='lhb_daily', status='empty', fetched_at=at('17:30:49', PREV), payload=[])]
    batch = dict(created_at=at('17:31', PREV), payload=dict(rule=audit.VERSION,
                 window=dict(buy_date=DAY, signal_date=PREV), rows=[dict(code='600001')],
                 sources=[{k: v for k, v in r.items() if k != 'payload'} for r in rows]))
    for t, day in [(at('20:31', PREV), PREV), (at('22:03', PREV), DAY),
                   (at('09:10'), PREV), (at('09:15'), PREV), (at('09:26'), PREV)]:
        rows.append(dict(api='lhb_daily', status='ready', fetched_at=t,
                         payload=[dict(thsCode='600002.SH', endDate=day)]))
    before = deepcopy((batch, rows))
    result = audit.compare_lhb(DAY, PREV, at('09:05'), batch, rows)
    assert result['frozen_count'] == 1 and len(result['comparisons']) == 1
    assert result['comparisons'][0]['added'] == ['600002']
    assert len(audit.compare_lhb(DAY, PREV, at('09:15'), batch, rows)['comparisons']) == 2
    assert before == (batch, rows)
    assert audit.compare_lhb(DAY, PREV, at('09:15'), batch, rows[1:])['reason'] == 'missing_frozen_receipt'
    batch['payload']['rows'] = []
    assert audit.compare_lhb(DAY, PREV, at('09:15'), batch, rows)['reason'] == 'baseline_mismatch'


@pytest.mark.asyncio
async def test_local_schedule_retries_until_verified_without_restart_or_poll(monkeypatch):
    calls = []
    async def fake(day, now, section):
        calls.append((section, now.strftime('%H:%M:%S')))
        assert day == DAY
        state = 'verified' if now >= at('09:26:30') else 'missing'
        return dict(delayed_verification=dict(state=state))

    monkeypatch.setattr(audit, 'report', fake)
    for name in ('_review_task', '_review_slot', '_verified_day', '_task'):
        monkeypatch.setattr(poll, name, None)
    for hm in ('09:05', '09:09', '09:14:45', '09:25:01', '09:26', '09:26:03', '09:26:15',
               '09:26:30', '09:26:45', '09:30'):
        poll.trigger(at(hm))
        if poll._review_task:
            await poll._review_task
    assert poll._task is None
    assert calls == [('preopen', '09:05:00'), ('preopen', '09:14:45'), ('final', '09:26:00'),
                     ('final', '09:26:15'), ('final', '09:26:30')]


@pytest.mark.asyncio
async def test_exchange_holiday_no_queries(monkeypatch):
    async def holiday():
        return ['2024-09-30', '2024-10-08']
    monkeypatch.setattr(audit.market_session, 'stored_calendar', holiday)
    monkeypatch.setattr(audit, 'engine', None)
    assert (await audit.report('2024-10-01', at('09:27', '2024-10-01')))['state'] == 'closed'
