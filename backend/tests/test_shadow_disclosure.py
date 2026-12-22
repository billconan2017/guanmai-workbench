"""Synthetic shadow receipts. No network, live portfolio or production files."""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import disclosure_guard
from app.services.recent_replay import choose_candidates
from app.shadow import feed_pool, ledger, runner
from app.shadow.feed_rules import cut

PREV, DAY, NEXT = '2026-12-21', '2026-12-22', '2026-12-23'
BAD, GOOD = '603360', '600658'
NOW = cut(DAY, 30) + timedelta(seconds=5)
ALERT = dict(code=BAD, name='甲科技', reason='其他风险警示', received_at=cut(PREV, 751).isoformat())


def frozen():
    captured = cut(DAY, -4) + timedelta(seconds=2)
    at = captured + timedelta(seconds=1)
    raw = [dict(code=k, time=DAY, name=name, qczf=3, qccje=50e6, qcwtje=1e8)
           for k, name in [(BAD, '甲科技'), (GOOD, '乙科技')]]
    rows = choose_candidates(raw, DAY, {GOOD})
    old = dict(created_at=cut(PREV, 480), payload=dict(rows=[dict(v, price=10) for v in raw]))
    sig = dict(row=rows[0], strategy='close_auction_v2', origin='prospective',
               previous_date=PREV, auction_fetched_at=captured.isoformat())
    pre = dict(created_at=at, payload=dict(primary=sig['strategy'], previous_date=PREV,
               signals=[sig], auction_decisions=[dict(code=GOOD, selected=True)],
               disclosure=dict(asof=captured.isoformat(), status='partial', blocked=[dict(ALERT)])))
    picked = {GOOD: dict(id=123, created_at=at, row=rows[0])}
    return old, pre, picked, dict(created_at=captured, id=3, payload=raw), {BAD: old['payload']['rows'][0]}


def test_preopen_verified_against_only_the_frozen_screen(monkeypatch):
    def no_read(*_):
        pytest.fail('a pure replay cannot consult the current watch')
    monkeypatch.setattr(disclosure_guard, 'screening', no_read)
    args = frozen()
    verified = feed_pool.verify(DAY, PREV, *args)
    assert list(verified['roster']) == [GOOD]
    assert BAD not in verified['leaders_candidates']
    assert '其他风险警示' in verified['skipped'][BAD]
    # The same raw pool without the recorded veto would have admitted both names.
    del args[1]['payload']['disclosure']
    with pytest.raises(ValueError, match='正式候选'):
        feed_pool.verify(DAY, PREV, *args)


@pytest.mark.parametrize('field', ['asof', 'received_at', 'available_at'])
def test_late_veto_never_justifies_a_frozen_discrepancy(field):
    args = frozen()
    risk = args[1]['payload']['disclosure']
    target = risk if field == 'asof' else risk['blocked'][0]
    target[field] = NOW.isoformat()
    with pytest.raises(ValueError, match='公告|证据'):
        feed_pool.verify(DAY, PREV, *args)


async def test_later_warning_cannot_change_official_audit_but_removes_new_risk(monkeypatch):
    old, pre, picked, auction, _ = frozen()
    picked[GOOD]['code'] = GOOD
    replies = []
    for item in (pre, old, auction, list(picked.values())):
        r = MagicMock()
        if isinstance(item, list):
            r.mappings.return_value.all.return_value = item
        else:
            r.mappings.return_value.first.return_value = item
        replies.append(r)
    fake = MagicMock()
    fake.connect.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=replies)
    monkeypatch.setattr(feed_pool, 'engine', fake)
    monkeypatch.setattr(feed_pool.leader_receipts, 'resolve', AsyncMock(return_value=({}, {})))
    now = cut(DAY, -3)
    item = dict(code=GOOD, name='乙科技', reason='停牌', received_at=now.isoformat())
    monkeypatch.setattr(disclosure_guard, 'screening', lambda *_: dict(status='ready', items=[item]))
    result = await feed_pool.read(DAY, [PREV, DAY], now)
    assert result['official_count'] == 1 and not result['roster']
    assert '停牌' in result['skipped'][GOOD]
    assert pre['payload']['signals'][0]['row']['code'] == GOOD


def signal(code=BAD, rank=1):
    q = cut(DAY, 30)
    return dict(day=DAY, id=code+'-signal', code=code, name='甲科技', formal=True,
                strategy=ledger.STRATEGIES[0], rank=rank, lots=2000, price=10.1, reason='双验',
                quote=q.isoformat(), received=(q+timedelta(seconds=1)).isoformat(),
                at=(q+timedelta(seconds=2)).isoformat(),
                limits=dict(t=DAY, h=11, l=9, base=10, observed_at=cut(DAY, -1).isoformat()),
                trigger=dict(signal_at=(q-timedelta(seconds=54)).isoformat(), reference=10.1))


@pytest.mark.parametrize('paused', [False, True])
async def test_buy_rechecks_after_collection_and_blocks_observer_too(monkeypatch, paused):
    account = ledger.initial()
    if paused:
        account.update(observer=ledger._book(10000),
                       pause=dict(active=True, hard=False, since=PREV, reason='暂停', won_day=None))
    docs = dict(ledger=account, gate=dict(day=PREV), source=dict(day=PREV))
    events = []

    async def collect(feed, now, days):
        events.append('received')
        feed.update(day=DAY, signals=[signal()], finished=True)

    def screen(day, now):
        assert (day, now) == (DAY, NOW)
        events.append('checked')
        return dict(status='partial', items=[ALERT])

    monkeypatch.setattr(runner.signals, 'collect', collect)
    monkeypatch.setattr(runner, 'clock', lambda: NOW)
    monkeypatch.setattr(disclosure_guard, 'screening', screen)
    assert await runner.step(docs, NOW, [PREV, DAY])
    assert events == ['received', 'checked']
    assert not docs['ledger']['orders'] and docs['ledger']['cash'] == 10000
    if paused:
        assert not docs['ledger']['observer']['orders'] and docs['ledger']['observer']['cash'] == 10000
    audit = docs['ledger']['decisions']
    assert len(audit) == 1 and audit[0]['state'] == 'blocked'
    assert ALERT.items() <= audit[0]['disclosure'].items()
    # A persisted blocked decision cannot later fill on a repeated signal.
    repeated, _ = ledger.advance(docs['ledger'], NOW, [PREV, DAY], [signal()])
    assert repeated['decisions'] == audit and not repeated['orders']


async def test_no_backdated_fill_if_check_finishes_late(monkeypatch):
    docs = dict(ledger=ledger.initial(), gate=dict(day=PREV),
                source=dict(day=DAY, status='观察中', finished=True, signals=[signal()]))
    times = iter([NOW, NOW + timedelta(seconds=55)])
    monkeypatch.setattr(runner, 'clock', lambda: next(times))
    monkeypatch.setattr(disclosure_guard, 'screening', lambda *_: dict(status='missing', items=[]))
    await runner.step(docs, NOW, [PREV, DAY])
    assert not docs['ledger']['orders']
    assert '验价迟到' in docs['ledger']['decisions'][0]['reason']


async def test_daily_observation_skips_warning_before_selecting_preferred(monkeypatch):
    feed = dict(day=DAY, signals=[signal(), signal(GOOD, 2)])
    async def fake(*args, **kwargs):
        feed['finished'] = True
    monkeypatch.setattr(runner, 'clock', lambda: NOW)
    monkeypatch.setattr(runner.signals, 'collect', fake)
    monkeypatch.setattr(runner.store, 'load_screen', lambda day: dict(feed=feed))
    monkeypatch.setattr(runner.store, 'save_screen', lambda *a: None)
    monkeypatch.setattr(disclosure_guard, 'screening', lambda *_: dict(status='ready', items=[ALERT]))
    feed.update(frozen_at=cut(DAY, -2).isoformat(), roster={}, status='观察中', tracks={})
    await runner.screen_day(NOW, [PREV, DAY])
    assert feed['preferred']['code'] == GOOD
    assert '其他风险警示' in feed['screened'][BAD+'-signal']


def test_entry_exclusion_never_blocks_existing_exit():
    state, _ = ledger.advance(ledger.initial(), NOW, [PREV, DAY], [signal()])
    assert state['orders'][-1]['side'] == 'buy'
    t = cut(NEXT, 30)
    packets = {BAD: dict(quote=dict(code=BAD, t=t.isoformat(), p=9.5, o=10, yc=10,
                                   l=9.45, h=10, v=1000, pc=-5),
                         received_at=t.isoformat(), limits=[dict(code=BAD, t=NEXT, h=11, l=9, base=10)])}
    state, _ = ledger.advance(state, t+timedelta(seconds=2), [PREV, DAY, NEXT],
                              packets=packets, blocked={BAD: ALERT})
    assert [x['side'] for x in state['orders']] == ['buy', 'sell']
