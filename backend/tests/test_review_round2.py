"""Independent-review round-2 regressions (2026-12-12).

Covers the reproduced findings: v=None price-complete buckets must survive
completed_bars and reach the prior-session fallback; comparable_volumes must
never return None holes; a 15:37 prior-day receipt is legitimately known next
morning; the 10:00 expiry must overwrite the persisted gate; deferred exits
must not cross as_of; auction batches must stop before every transport start.
"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from app.services import dynamic_entry as dynamic, paper_account as account
from app.services.data_evidence import SH

DAY = '2026-12-11'
PRIOR = ['2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10']
CODE = '600001'


def at(d, hm):
    return datetime.fromisoformat(f'{d}T{hm}:00').replace(tzinfo=SH)


def bars(v_last):
    pairs = [('09:35', 10, 10.04, 100), ('09:40', 10.04, 10.08, 100),
             ('09:45', 10.08, 10.12, 100), ('09:50', 10.12, 10.18, v_last)]
    return [dict(t=f'{DAY} {t}:00', o=o, c=c, h=c + .01, l=o - .01, v=v, sf=0, code=CODE,
                 observed_at=at(DAY, t) + timedelta(seconds=5), source_at=at(DAY, t),
                 execution_local=True, quality='ok', complete=True, source='wb_market_minute',
                 volume_basis='sampled_counter',
                 data_bucket=dict(complete=True, sampled_minutes=5, points=[]))
            for t, o, c, v in pairs]


class Result:
    def __init__(self, values):
        self.values = values

    def mappings(self):
        return self

    def all(self):
        return self.values


class DB:
    """Mock v_minute_ok reader; receipt_mode controls prior-day observed_at."""
    def __init__(self, case='ok', receipt_mode='fast'):
        self.case = case
        self.receipt_mode = receipt_mode
        self.calls = []

    async def execute(self, sql, param):
        self.calls.append(param['d'])
        rows = []
        now = at(DAY, '09:51')
        for i in range(6):
            dt = at(param['d'], '09:44') + timedelta(minutes=i)
            if self.receipt_mode == 'late_receipt':
                observed = at(param['d'], '15:37')
            elif self.receipt_mode == 'future':
                observed = now + timedelta(seconds=1)
            else:
                observed = dt + timedelta(seconds=2)
            rows.append(dict(code=('600002' if self.case == 'wrong_code' else CODE),
                             minute=dt, source_at=dt + timedelta(seconds=1),
                             observed_at=observed, quality='ok',
                             open=10, high=11, low=9, price=10,
                             volume=100 + 30 * i, amount=200 + 300 * i))
        if self.case == 'wrong_slot':
            for r in rows:
                for f in ('minute', 'source_at', 'observed_at'):
                    r[f] += timedelta(minutes=20)
        return Result(rows)


def test_completed_bars_keeps_price_complete_volume_missing_bucket():
    now = at(DAY, '09:51')
    kept = dynamic.completed_bars(bars(None), now)
    assert len(kept) == 4 and kept[-1]['v'] is None
    # A known non-positive volume still disqualifies; invalid prices too.
    assert len(dynamic.completed_bars(bars(0), now)) == 3
    bad = bars(None)
    bad[-1]['c'] = None
    assert len(dynamic.completed_bars(bad, now)) == 3


def test_comparable_volumes_rejects_none_holes():
    recent = [dict(v=v, volume_basis='sampled_counter', execution_local=True,
                   source='wb_market_minute') for v in (100, 100, 100, None)]
    assert dynamic.comparable_volumes(recent) is None
    recent[-1]['v'] = 150
    assert dynamic.comparable_volumes(recent) == [100, 100, 100, 150]


@pytest.mark.parametrize('case,receipt,confirmed', [
    ('ok', 'fast', True),
    ('ok', 'late_receipt', True),     # 15:37 prior-day receipt known next morning
    ('wrong_code', 'fast', False),
    ('wrong_slot', 'fast', False),
    ('ok', 'future', False),          # receipt after the decision instant invisible
])
def test_fallback_wired_through_production_attach(case, receipt, confirmed, monkeypatch):
    from app.services import minute_bars
    monkeypatch.setattr(minute_bars, '_archived_rows', lambda *a, **k: {})
    db = DB(case, receipt)
    now = at(DAY, '09:51')
    packet = {'minutes': bars(None), 'minutes1': []}
    asyncio.run(account.attach_fallback_volumes(db, [{'code': CODE}], {CODE: packet},
                                                DAY, now, PRIOR + [DAY]))
    assert len(db.calls) == 5                      # history actually read
    assert packet.get('fallback_days')             # packet-level wiring
    assert packet['minutes'][-1].get('fallback_days')  # bar-level wiring
    gate = dynamic.signal(packet['minutes'], now, False, minutes1=[])
    assert (gate['state'] == 'confirmed') is confirmed
    if confirmed:
        ev = gate['volume_evidence']
        assert ev['method'] == 'prior_sessions_fallback'
        assert ev['values'][-1] == 150.0           # mean of prior same-slot volumes


def test_prior_day_revision_latest_known_wins():
    now = at(DAY, '09:51')
    d = PRIOR[-1]
    rows = []
    for i in range(6):
        dt = at(d, '09:44') + timedelta(minutes=i)
        rows.append(dict(code=CODE, minute=dt, source_at=dt + timedelta(seconds=1),
                         observed_at=dt + timedelta(seconds=2), quality='ok',
                         open=10, high=11, low=9, price=10, volume=100, amount=200))
    # A later revision of the 09:49 minute, received 15:37 same prior day.
    # Counter basis: the revised closing counter 1000 minus baseline 100 = 900.
    rev = dict(rows[5]); rev['volume'] = 1000; rev['observed_at'] = at(d, '15:37')
    bar = dict(t=f'{DAY} 09:50:00', volume_basis='sampled_counter', fallback_days={d: rows + [rev]})
    fb = dynamic.fallback_volume(bar, now)
    assert fb['values'] == [900.0]                 # latest known revision preferred


def test_ten_oclock_expiry_overwrites_persisted_gate():
    def initial():
        s = account.initial(at(DAY, '09:00'))
        s['rules'].update(version=dynamic.VERSION, effective_at=at(DAY, '09:00').isoformat())
        return s
    cand = dict(id=701, code=CODE, name='测试', strategy=dynamic.STRATEGY, trade_date=DAY,
                created_at=at(DAY, '09:30'),
                evidence=dict(previous_date='2026-12-10',
                              source_frozen_at='2026-12-10T17:20:00+08:00', opening_eligible=False))

    def room(t, minutes):
        return dict(minutes=minutes, minutes1=[], minutes_observed_at=at(DAY, t).isoformat(),
                    quote=dict(t=f'{DAY} {t}:00', p=10.36, yc=10, pc=3.6, v=100, h=10.4, l=10),
                    limits=[dict(t=DAY, h=11, l=9)], sector=dict(allowed=True))
    s = initial()
    s, _ = account.advance(s, at(DAY, '09:55'), [DAY], [cand], {CODE: room('09:55', [])}, dict(allowed=True))
    assert s['gates']['701']['state'] == 'waiting'
    s, r = account.advance(s, at(DAY, '10:00'), [DAY], [cand], {CODE: room('10:00', [])}, dict(allowed=True))
    g = s['gates']['701']
    assert g['state'] == 'expired' and g['issue'] == 'missing_bars'
    assert g['terminal_at'] == at(DAY, '10:00').isoformat() and g['missing_bars']
    assert r['decisions'][0]['state'] == 'expired'
    # Later rounds keep the terminal verdict, never resurrect 'waiting'.
    s, _ = account.advance(s, at(DAY, '10:05'), [DAY], [cand], {CODE: room('10:05', [])}, dict(allowed=True))
    assert s['gates']['701']['state'] == 'expired'


def test_deferred_exit_cannot_cross_asof():
    from app.services.strict_portfolio import strict_simulate
    cal = ['2026-06-15', '2026-06-16', '2026-06-17']
    cutoff = '2026-06-16T15:35:00+08:00'
    cand = [dict(day=cal[0], code='600777', score=10., entry_price=10.,
                 signal_received_at=cal[0] + 'T09:39:00+08:00')]
    bars = {'600777': {cal[0]: dict(o=10., h=10.5, l=9.8, c=10., pc=10., v=1000.),
                       cal[1]: dict(o=9., h=9., l=9., c=9., pc=10., v=1000.),
                       cal[2]: dict(o=9.4, h=9.9, l=9.2, c=9.8, pc=9., v=1000.)}}
    receipts = {'600777': {d: dict(first_available_at=d + 'T15:35:00+08:00',
                                   origin='pg_evidence', revision='r1') for d in cal[:2]}}
    early = strict_simulate(cand, bars, cal, cal[0], cal[-1], 1, as_of=cutoff, bars_receipts=receipts)
    assert early['trades'] == [] and early['open_positions'] == 1
    assert early['complete'] is False              # deferred, not silently closed
    receipts_all = {'600777': {d: dict(first_available_at=d + 'T15:35:00+08:00',
                                       origin='pg_evidence', revision='r1') for d in cal}}
    late = strict_simulate(cand, bars, cal, cal[0], cal[-1], 1,
                           as_of=cal[2] + 'T15:35:00+08:00', bars_receipts=receipts_all)
    assert [t['exit'] for t in late['trades']] == [cal[2]]


def test_partial_batch_timeout_counts_as_unhealthy():
    from app.services import auction_poll as ap
    partial_timeout = {'ok': True, 'code': 'partial_data',
                       '_meta': {'batchErrors': ['deadline_exceeded']}}
    assert ap.is_timeout(partial_timeout) and ap.is_rate_error(partial_timeout)
    partial_rate = {'ok': True, 'code': 'partial_data', '_meta': {'batchErrors': ['429']}}
    assert ap.is_rate_error(partial_rate)
    clean = {'ok': True, 'code': 0, '_meta': {'batchErrors': []}}
    assert not ap.is_timeout(clean) and not ap.is_rate_error(clean)


def test_client_deadline_stops_later_batches(monkeypatch):
    from app.liangmai.client import LiangmaiClient
    client = LiangmaiClient.__new__(LiangmaiClient)
    client._transport_deadline = None
    sent = []

    async def fake_request(api, params, timeout=None, **kw):
        sent.append((datetime.now(SH).strftime('%H:%M:%S'), params['stock_codes']))
        await asyncio.sleep(0)
        return {'ok': True, 'code': 0, 'data': [{'dm': c} for c in params['stock_codes'].split(',')],
                '_meta': {'remoteCalls': 1}}
    client._request = fake_request
    stop = datetime.now(SH) + timedelta(milliseconds=30)
    client._transport_deadline = lambda: stop

    async def slow_request(api, params, timeout=None, **kw):
        sent.append(params['stock_codes'])
        await asyncio.sleep(0.05)
        return {'ok': True, 'code': 0, 'data': [{'dm': c} for c in params['stock_codes'].split(',')],
                '_meta': {'remoteCalls': 1}}
    client._request = slow_request
    codes = [f'{600000+i}' for i in range(50)]
    out = asyncio.run(client._batches('market_quote_multi', codes, 12))
    # First batch may go out before the deadline; later batches must not.
    assert len(sent) == 1 and out['_meta']['deadlineStopped'] is True
    assert out['code'] == 'partial_data'
    assert set(out['_meta']['missingCodes']) == set(codes[20:])
