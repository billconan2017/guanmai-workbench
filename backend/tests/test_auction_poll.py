"""Opening-auction poller acceptance: window/cadence/backoff logic, frozen
50-code composition (20+20+10), per-round receipt quality, the 09:25 hard stop
and the independent read-only final-match verification.

DB tests run only inside the disposable cluster (FUPAN_TEST_DB=1).
"""
import json
import os
from datetime import date, datetime, timedelta

import pytest

from app.services import auction_poll as ap
from app.services.data_evidence import SH

DAY = '2026-12-14'          # Monday
PREV = '2026-12-11'


def at(hm, day=DAY):
    return datetime.fromisoformat(f'{day}T{hm}+08:00')


# --- window / cadence / backoff (pure logic) --------------------------------

def test_window_and_stop():
    assert ap.in_window(at('09:15:00'))
    assert ap.in_window(at('09:24:59'))
    assert not ap.in_window(at('09:25:00'))     # hard stop: no new ordinary round
    assert not ap.in_window(at('09:14:59'))
    assert not ap.in_window(at('09:25:00', day='2026-12-13'))  # Saturday
    assert ap.round_due(at('09:15:00'), None, 15)
    assert not ap.round_due(at('09:15:10'), at('09:15:00'), 15)
    assert ap.round_due(at('09:15:15'), at('09:15:00'), 15)
    assert not ap.round_due(at('09:25:00'), at('09:24:50'), 15)


def test_backoff_after_three_consecutive_rate_rounds():
    cadence, streak, switched = ap.CADENCE, 0, False
    bad = {'ok': False, 'code': '429'}
    for i in range(2):
        cadence, streak, switched = ap.next_cadence(cadence, streak, False)
        assert cadence == 15 and not switched
    cadence, streak, switched = ap.next_cadence(cadence, streak, False)
    assert cadence == 30 and switched and streak == 3
    # stays 30 while errors continue, no double-count
    cadence, streak, switched = ap.next_cadence(cadence, streak, False)
    assert cadence == 30 and not switched
    # one clean round restores 15s
    cadence, streak, switched = ap.next_cadence(cadence, streak, True)
    assert cadence == 15 and streak == 0 and not switched
    assert ap.is_rate_error({'code': '429'})
    assert ap.is_rate_error({'code': 0, '_meta': {'batchErrors': ['429']}})
    assert ap.is_timeout({'code': 'deadline_exceeded'})
    assert not ap.is_rate_error({'code': 0})


def test_quote_metrics_source_age_and_fields():
    received = at('09:16:00')
    row = dict(code='600000', t='2026-12-14 09:15:45', p=10.0, yc=9.8,
               o=10.0, h=10.1, l=9.9, v=1200)
    m = ap.quote_metrics(row, received)
    assert m['source_fresh'] and m['source_age_seconds'] == 15.0
    assert m['price_valid'] and m['fields_valid_count'] == 6
    stale = ap.quote_metrics(dict(row, t='2026-12-14 09:15:20'), received)
    assert not stale['source_fresh'] and stale['source_age_seconds'] == 40.0
    future = ap.quote_metrics(dict(row, t='2026-12-14 09:16:05'), received)
    assert not future['source_fresh']            # future source rows never count
    missing = ap.quote_metrics(dict(row, t=None, p=None), received)
    assert not missing['price_valid'] and missing['source_age_seconds'] is None


def test_summarize_round_counts_only_frozen_codes():
    codes = ['600000', '000001', '002001']
    rows = [dict(code='600000', t='2026-12-14 09:15:50', p=10.0, yc=9.8),
            dict(code='000001', t='2026-12-14 09:15:10', p=12.0, yc=12.0),
            dict(code='999999', t='2026-12-14 09:15:50', p=1.0, yc=1.0)]
    s = ap.summarize_round(rows, codes, at('09:16:00'))
    assert s['received'] == 2 and s['missing'] == ['002001']
    assert s['source_fresh'] == 1 and s['price_valid'] == 2


# --- frozen universe + DB rounds (isolated cluster) --------------------------

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_frozen_universe_20_20_10_and_short_groups():
    from sqlalchemy import text
    from app.database import engine
    hot = [f'{600000+i}' for i in range(30)]
    obs_rows = [dict(code=f'{i:06d}', name=f'n{i}') for i in range(25)] + \
               [dict(code=c, name='x') for c in hot[:5]]   # overlap must not double-count
    picks = ['002001', '002002', '002003', '002004', '002005', '002006',
             '002007', '002008', '002009', '002010', '002011', '600000']  # 600000 already taken
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date=:d"), {'d': PREV})
        await c.execute(text("DELETE FROM wb_paper_signals WHERE trade_date=:d"), {'d': PREV})
        await c.execute(text("""INSERT INTO wb_paper_batches(trade_date,phase,payload)
            VALUES(:d,'review',CAST(:p AS JSONB))"""),
            {'d': PREV, 'p': json.dumps({'hot_codes': hot, 'rows': obs_rows,
                                         'observation': {'rows': obs_rows}})})
        for i, code in enumerate(picks):
            await c.execute(text("""INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence)
                VALUES(:d,'hot_auction_v1',:c,:n,'{}')"""), {'d': PREV, 'c': code, 'n': code})
    codes, groups, prov = await ap.frozen_universe(DAY)
    assert len(codes) == 50 and len(set(codes)) == 50
    # The scarce groups reserve their quota first; hot is then topped up from
    # the same frozen ranking (see test_scarce_observation_keeps_quota_before_hot).
    assert len(groups['hot']) == 20 and set(groups['hot']) <= set(hot)
    assert len(groups['obs']) == 20
    assert len(groups['pick']) == 10
    # No code is ever counted twice, whichever group claims it first.
    assert len(set(groups['hot']) | set(groups['obs']) | set(groups['pick'])) == 50
    assert not (set(groups['hot']) & set(groups['obs']))
    assert not (set(groups['pick']) & set(groups['obs']))
    assert prov['state'] == 'frozen' and prov['previous_date'] == PREV
    # Short groups are reported, never padded.
    async with engine.begin() as c:
        await c.execute(text("UPDATE wb_paper_batches SET payload=CAST(:p AS JSONB) WHERE trade_date=:d"),
                        {'d': PREV, 'p': json.dumps({'hot_codes': hot[:3], 'rows': obs_rows[:2],
                                                     'observation': {'rows': obs_rows[:2]}})})
        await c.execute(text("DELETE FROM wb_paper_signals WHERE trade_date=:d"), {'d': PREV})
    codes2, groups2, prov2 = await ap.frozen_universe(DAY)
    # Nothing is padded: 3 hot + 2 obs distinct records give 5 real codes, and the
    # honest shortage is reported per group quota (no quota is silently reshaped).
    assert len(codes2) == 5 and len(set(codes2)) == 5
    assert {k: len(v) for k, v in groups2.items()} == {'hot': 0, 'obs': 5, 'pick': 0}
    assert prov2['short'] == {'hot': 20, 'obs': 15, 'pick': 10}
    assert prov2['pool_sizes'] == {'hot': 3, 'obs': 2, 'pick': 2}
    assert [o['index'] for o in prov2['order']] == [1, 2, 3, 4, 5]
    # cleanup
    try:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date=:d"), {'d': PREV})
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_1211_real_pool_reaches_50_with_scarce_group_first():
    """The real 2026-12-11 pool: observation/preparation records are scarce
    (24 each) while hot carries 214 and the day has 36 signals. Reserving the
    scarce groups first must still yield 50 DISTINCT real codes, with a
    reproducible order and the hot group topped up from the same frozen pool."""
    from sqlalchemy import text
    from app.database import engine
    hot = [f'{600000 + i:06d}' for i in range(214)]
    obs_rows = [dict(code=f'{1 + i:06d}', name=f'o{i}') for i in range(24)]
    prep_rows = [dict(code=f'{1 + i:06d}', name=f'p{i}') for i in range(24)]
    signals = [f'{300000 + i:06d}' for i in range(36)]
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date=:d"), {'d': PREV})
        await c.execute(text("DELETE FROM wb_paper_signals WHERE trade_date=:d"), {'d': PREV})
        await c.execute(text("""INSERT INTO wb_paper_batches(trade_date,phase,payload)
            VALUES(:d,'review',CAST(:p AS JSONB))"""),
            {'d': PREV, 'p': json.dumps({'hot_codes': hot, 'rows': prep_rows,
                                         'observation': {'rows': obs_rows}})})
        for code in signals:
            await c.execute(text("""INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence)
                VALUES(:d,'hot_auction_v1',:c,:n,'{}')"""), {'d': PREV, 'c': code, 'n': code})
    codes, groups, prov = await ap.frozen_universe(DAY)
    assert len(codes) == 50 and len(set(codes)) == 50, '50 个不同真实代码'
    assert {k: len(v) for k, v in groups.items()} == {'hot': 20, 'obs': 20, 'pick': 10}
    # scarce groups keep their own records first: obs comes from the funnel,
    # pick from the preparation ranking, neither is starved by the big hot pool
    assert set(groups['obs']) <= {r['code'] for r in obs_rows}
    # pick uses the frozen preparation ranking first, then today's signals;
    # only 5 prep codes remain free, so the last 5 slots come from the signals.
    assert set(groups['pick']) <= {r['code'] for r in prep_rows} | set(signals)
    assert sum(1 for c in groups['pick'] if c in signals) <= 6   # 4 prep codes stay free
    assert all(c not in hot for c in groups['pick'])
    # backfull from the same frozen hot pool, never invented
    assert set(groups['hot']) <= set(hot)
    assert prov['filled_from']['hot'] in ('own', 'own+backfill')
    assert prov['short'] == {}
    # presentation order is reproducible: stable allocation + explicit indices
    codes2, groups2, prov2 = await ap.frozen_universe(DAY)
    assert codes2 == codes and groups2 == groups and prov2['order'] == prov['order']
    # GROUP_SIZES order (hot, obs, pick) defines the frozen code order; 'order'
    # records the same allocation with explicit 1..50 indices for the view.
    assert [o['code'] for o in prov['order']] == codes
    assert codes[:len(groups['hot'])] == groups['hot']
    assert prov['allocation_order'][0] == 'obs' and prov['allocation_order'][1] == 'pick'
    try:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date=:d"), {'d': PREV})
            await c.execute(text("DELETE FROM wb_paper_signals WHERE trade_date=:d"), {'d': PREV})
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_scarce_observation_keeps_quota_before_hot():
    """Old bug: hot took the first 20 and the scarce observation funnel was left
    with whatever hot had already eaten (20 hot + 6 obs + 10 pick = 36). A
    scarce group must now reserve its quota first, then be topped up."""
    from sqlalchemy import text
    from app.database import engine
    obs_codes = [f'{600000 + i:06d}' for i in range(24)]   # all of them also rank in hot
    hot = [f'{600000 + i:06d}' for i in range(60)]          # plenty left after obs takes 20
    obs_rows = [dict(code=c, name=c) for c in obs_codes]
    picks = [f'{300000 + i:06d}' for i in range(10)]
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date=:d"), {'d': PREV})
        await c.execute(text("DELETE FROM wb_paper_signals WHERE trade_date=:d"), {'d': PREV})
        await c.execute(text("""INSERT INTO wb_paper_batches(trade_date,phase,payload)
            VALUES(:d,'review',CAST(:p AS JSONB))"""),
            {'d': PREV, 'p': json.dumps({'hot_codes': hot, 'rows': obs_rows,
                                         'observation': {'rows': obs_rows}})})
        for code in picks:
            await c.execute(text("""INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence)
                VALUES(:d,'hot_auction_v1',:c,:n,'{}')"""), {'d': PREV, 'c': code, 'n': code})
    codes, groups, prov = await ap.frozen_universe(DAY)
    assert {k: len(v) for k, v in groups.items()} == {'hot': 20, 'obs': 20, 'pick': 10}
    assert len(codes) == 50 and len(set(codes)) == 50
    # the funnel is never starved: its first 20 records are reserved for obs,
    # and hot keeps only the codes the funnel did not claim (no double counting)
    assert set(groups['obs']) == set(obs_codes[:20])
    assert not (set(groups['hot']) & set(groups['obs']))
    assert set(groups['hot']) <= set(hot)
    # pick starts from the frozen preparation ranking (which here equals the
    # funnel rows) and only the freed signals are appended, never invented.
    assert set(groups['pick']) <= {r['code'] for r in obs_rows} | set(picks)
    assert sum(1 for c in groups['pick'] if c in picks) >= 1
    try:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_paper_batches WHERE trade_date=:d"), {'d': PREV})
            await c.execute(text("DELETE FROM wb_paper_signals WHERE trade_date=:d"), {'d': PREV})
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_round_receipts_idempotent_and_final_verification(monkeypatch):
    from sqlalchemy import text
    from app.database import engine
    codes = ['600000', '000001']
    groups = {'hot': ['600000'], 'obs': ['000001'], 'pick': []}
    prov = dict(state='frozen', previous_date=PREV)
    rows = [dict(code='600000', t='2026-12-14 09:15:50', p=10.0, yc=9.8, o=10.0, h=10.1, l=9.9, v=100),
            dict(code='000001', t='2026-12-14 09:15:48', p=12.0, yc=12.0, o=12.0, h=12.1, l=11.9, v=200)]

    async def fake_call(api, params=None, ttl=0, timeout=None, **kwargs):
        assert api == 'market_quote_multi'
        assert params['stock_codes'] == '600000,000001'
        return {'ok': True, 'code': 0, 'data': rows, '_meta': {'remoteCalls': 1, 'elapsedMs': 120}}

    monkeypatch.setattr(ap.liangmai, 'call', fake_call)
    sim = [at('09:16:00')]
    def sim_clock():
        sim[0] += timedelta(seconds=1)
        return sim[0]
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM wb_auction_poll_rounds WHERE trade_date=:d"), {'d': DAY})
        await c.execute(text("DELETE FROM wb_auction_poll_days WHERE trade_date=:d"), {'d': DAY})
        await c.execute(text("DELETE FROM wb_quote_observations WHERE trade_date=:d AND source='auction_poll'"), {'d': date.fromisoformat(DAY)})
    r1 = await ap.poll_round(DAY, codes, groups, 1, 15, clock=sim_clock)
    assert r1['received_count'] == 2 and r1['source_fresh'] == 2 and r1['price_valid'] == 2
    assert r1['fields_valid_total'] == 12
    # retry of the same round number is idempotent (no duplicate rows)
    await ap.poll_round(DAY, codes, groups, 1, 15, clock=sim_clock)
    async with engine.connect() as c:
        n = (await c.execute(text("SELECT count(*) FROM wb_auction_poll_rounds WHERE trade_date=:d"), {'d': DAY})).scalar()
        obs = (await c.execute(text("SELECT count(*) FROM wb_quote_observations WHERE trade_date=:d AND source='auction_poll'"), {'d': date.fromisoformat(DAY)})).scalar()
    assert n == 1 and obs == 2
    # Final verification without stored auction evidence: honest missing state.
    v = await ap.verify_final(DAY, codes)
    assert v['state'] == 'evidence_missing'
    # With stored 09:26 ranking evidence: independent match, no new request.
    # Real four-ranking row shape: NO match price column at all.
    ranking = [dict(code='600000', name='浦发银行', time=DAY, period='0', qczf=2.04, qccje=1e7, qcwtje=1.1e7, openAmt=2e7),
               dict(code='000001', name='平安银行', time=DAY, period='0', qczf=4.17, qccje=2e7, qcwtje=2.1e7, openAmt=3e7)]
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM wb_evidence WHERE trade_date=:d AND api LIKE 'auction_rank:%'"), {'d': DAY})
        await c.execute(text("""INSERT INTO wb_evidence(api,trade_date,status,payload,row_count,fetched_at)
            VALUES('auction_rank:auction_morning_grab_amount',:d,'ready',CAST(:p AS JSONB),2,now())"""),
            {'d': DAY, 'p': json.dumps(ranking)})
    calls = []
    async def no_call(*a, **k):
        calls.append(a)
        raise AssertionError('final verification must not issue provider requests')
    monkeypatch.setattr(ap.liangmai, 'call', no_call)
    # The four-ranking rows in this environment carry NO match price (only
    # qczf/qccje/qcwtje/openAmt): the honest result is zero comparable codes,
    # never checked=len(codes). A price column that does exist is used.
    v2 = await ap.verify_final(DAY, codes)
    assert v2['state'] == 'no_comparable_prices' and not calls
    assert v2['checked'] == 0 and v2['comparable'] == 0 and v2['requested'] == 2
    assert {a['code'] for a in v2['absent']} == {'600000', '000001'}
    assert all(a['reason'] == 'no_match_price' for a in v2['absent'])
    assert v2['diagnostic']['rank_rows_with_price'] == 0
    assert v2['diagnostic']['rank_rows_without_price'] == 2
    # A real match price column ('当前价'/'p') is compared for real.
    ranking2 = [dict(code='600000', name='浦发银行', time=DAY, period='0', **{'当前价': 10.0}),
                dict(code='000001', name='平安银行', time=DAY, period='0', **{'当前价': 12.5})]
    async with engine.begin() as c:
        await c.execute(text("UPDATE wb_evidence SET payload=CAST(:p AS JSONB) WHERE trade_date=:d AND api='auction_rank:auction_morning_grab_amount'"),
                        {'d': DAY, 'p': json.dumps(ranking2)})
    v3 = await ap.verify_final(DAY, codes)
    assert v3['state'] == 'verified' and not calls
    assert v3['checked'] == 2 and v3['comparable'] == 2
    assert v3['matched'] == 1                      # 600000 last poll == match
    assert any(m['code'] == '000001' for m in v3['mismatched'])
    # One side missing the price is absent with a reason, never a pass.
    ranking3 = [dict(code='600000', name='浦发银行', time=DAY, period='0', **{'当前价': 10.0})]
    async with engine.begin() as c:
        await c.execute(text("UPDATE wb_evidence SET payload=CAST(:p AS JSONB) WHERE trade_date=:d AND api='auction_rank:auction_morning_grab_amount'"),
                        {'d': DAY, 'p': json.dumps(ranking3)})
    v4 = await ap.verify_final(DAY, codes)
    assert v4['checked'] == 1 and v4['comparable'] == 1 and v4['matched'] == 1
    assert [a for a in v4['absent'] if a['code'] == '000001'][0]['reason'] == 'no_match_price'
    # Post-close official check: without official open prices it stays missing.
    v5 = await ap.verify_official_close(DAY, codes)
    assert v5['state'] == 'official_missing' and v5['checked'] == 0
    try:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_auction_poll_rounds WHERE trade_date=:d"), {'d': DAY})
            await c.execute(text("DELETE FROM wb_quote_observations WHERE trade_date=:d AND source='auction_poll'"), {'d': date.fromisoformat(DAY)})
            await c.execute(text("DELETE FROM wb_evidence WHERE trade_date=:d AND api LIKE 'auction_rank:%'"), {'d': DAY})
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_run_day_stops_at_0925_and_counts_backoff(monkeypatch):
    """Simulated clock: 3 consecutive 429 rounds switch to 30s; the loop never
    starts a round at/after 09:25 and finalizes with the independent check."""
    from sqlalchemy import text
    from app.database import engine
    codes = ['600000']
    fake_now = [at('09:15:00')]

    def clock():
        return fake_now[0]

    async def fake_gate(day):
        return True

    async def fake_universe(day):
        return codes, {'hot': codes, 'obs': [], 'pick': []}, dict(state='frozen', previous_date=PREV)

    responses = iter([{'ok': False, 'code': '429'}, {'ok': False, 'code': '429'},
                      {'ok': False, 'code': '429'},
                      {'ok': True, 'code': 0, 'data': [dict(code='600000', t='2026-12-14 09:16:03', p=10.0, yc=9.8)]}])

    async def fake_call(api, params=None, ttl=0, timeout=None, **kwargs):
        try:
            r = next(responses)
        except StopIteration:
            r = {'ok': True, 'code': 0, 'data': []}
        # advance the simulated clock by the request duration
        fake_now[0] += timedelta(seconds=1)
        return r

    async def fake_sleep(seconds):
        fake_now[0] += timedelta(seconds=seconds)

    async def fake_verify(day, codes):
        return dict(state='evidence_missing', checked=0)

    monkeypatch.setattr(ap, 'trading_gate', fake_gate)
    monkeypatch.setattr(ap, 'frozen_universe', fake_universe)
    monkeypatch.setattr(ap.liangmai, 'call', fake_call)
    monkeypatch.setattr(ap, '_sleep', fake_sleep)
    monkeypatch.setattr(ap, 'verify_final', fake_verify)
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM wb_auction_poll_rounds WHERE trade_date=:d"), {'d': DAY})
        await c.execute(text("DELETE FROM wb_auction_poll_days WHERE trade_date=:d"), {'d': DAY})
    report = await ap.run_day(DAY, clock=clock)
    assert report['state'] == 'stopped'
    assert report['backoff_count'] == 1
    assert report['rounds'] >= 4
    async with engine.connect() as c:
        rows = (await c.execute(text("SELECT round,started_at,cadence,rate_error FROM wb_auction_poll_rounds WHERE trade_date=:d ORDER BY round"), {'d': DAY})).all()
        d = (await c.execute(text("SELECT state,backoff_count,final_verification FROM wb_auction_poll_days WHERE trade_date=:d"), {'d': DAY})).first()
    # every ordinary round started strictly before 09:25
    assert all(r.started_at.astimezone(SH).strftime('%H:%M:%S') < '09:25:00' for r in rows)
    # first three rounds 15s cadence with rate errors, then 30s
    assert [r.cadence for r in rows[:3]] == [15, 15, 15]
    assert all(r.rate_error for r in rows[:3])
    assert rows[3].cadence == 30
    assert d.state == 'stopped' and d.backoff_count == 1
    assert d.final_verification['state'] == 'evidence_missing'
    try:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_auction_poll_rounds WHERE trade_date=:d"), {'d': DAY})
            await c.execute(text("DELETE FROM wb_auction_poll_days WHERE trade_date=:d"), {'d': DAY})
            await c.execute(text("DELETE FROM wb_quote_observations WHERE trade_date=:d AND source='auction_poll'"), {'d': date.fromisoformat(DAY)})
    finally:
        await engine.dispose()


# Source clocks and transport timing can be tested without a live database.
def test_intersection_is_not_min_of_independent_counts():
    sample = [
        dict(code='600000', p=0, yc=20, t=at('09:15:59'), v=0),
        dict(code='600001', p=10, yc=20, t=at('09:15:29'), v=500),
        dict(code='600002', p=10, yc=20, t=at('09:15:30'), v=0),
    ]
    out = ap.summarize_round(sample, [r['code'] for r in sample], at('09:16:00'))
    assert out['source_fresh'] == out['price_valid'] == 2
    assert out['fresh_priced_count'] == 1
    assert out['per_code']['600002']['zero_volume'] is True
    assert out['per_code']['600002']['halted'] is None
    assert out['per_code']['600002']['values']['v'] == 0


@pytest.mark.parametrize('stamp,arrival,close', [
    ('09:15:05', '09:15:04', '09:15:07'),  # first batch sees a future stamp
    ('09:15:00', '09:15:19', '09:15:31'),  # stale on last batch
    ('09:14:57', '09:15:03', '09:15:05'),  # not an auction observation
    ('09:24:58', '09:24:59', '09:25:00'),  # ordinary poll closed
])
def test_archive_requires_a_timely_in_window_price(stamp, arrival, close):
    m = ap.quote_metrics(dict(code='600000', p=3, yc=3, t=at(stamp)), at(close),
                         batch_received=at(arrival))
    assert m['usable'] is False
    assert m['batch_received_at'] == at(arrival).isoformat()
    assert m['zero_volume'] is None


@pytest.fixture
def auction_sim(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    class Sim:
        now = at('09:15:00')
        codes = [str(600000+i) for i in range(50)]
        calls = []
        rounds = []
        archived = []
        denied = 0
        latency = 1.5
        override = {}

        @staticmethod
        def clock():
            return Sim.now

        @staticmethod
        async def sleep(seconds):
            Sim.now += timedelta(seconds=seconds)

        @staticmethod
        async def live(day):
            return True

        @staticmethod
        async def frozen(day):
            return Sim.codes, {'hot': Sim.codes[:20], 'obs': Sim.codes[20:40],
                               'pick': Sim.codes[40:]}, {'state': 'frozen'}

        @staticmethod
        async def verify(*args):
            return {'state': 'evidence_missing'}

        @staticmethod
        async def call(api, params, *, ttl, timeout, deadline):
            assert api == 'market_quote_multi' and ttl == 0
            assert Sim.now < deadline() <= at('09:25:00')
            requested = params['stock_codes'].split(',')
            Sim.calls.append((Sim.now, requested))
            await Sim.sleep(Sim.latency)
            if Sim.denied:
                Sim.denied -= 1
                return {'ok': False, 'code': 'partial_data',
                        '_meta': {'batchErrors': ['429'], 'remoteCalls': 1}}
            return {'ok': True, 'code': 0, '_meta': {'remoteCalls': 1},
                    'data': [dict(dict(code=c, t=Sim.now.isoformat(), p=12.0, yc=10.0,
                                       v=100, o=0, h=0, l=0), **Sim.override.get(c, {}))
                             for c in requested]}

        @staticmethod
        @asynccontextmanager
        async def begin():
            yield Sim

        @staticmethod
        async def execute(sql, args):
            if 'INSERT INTO wb_auction_poll_rounds' in str(sql):
                Sim.rounds.append(args)
                await Sim.sleep(.125)
                return SimpleNamespace(scalar=lambda: args['round'])
            if 'INSERT INTO wb_quote_observations' in str(sql):
                Sim.archived.extend(args)

    monkeypatch.setattr(ap.disclosure_guard, 'screening', lambda *args: {})
    monkeypatch.setattr(ap, 'engine', Sim)
    monkeypatch.setattr(ap, 'trading_gate', Sim.live)
    monkeypatch.setattr(ap, 'frozen_universe', Sim.frozen)
    monkeypatch.setattr(ap.liangmai, 'call', Sim.call)
    monkeypatch.setattr(ap, '_sleep', Sim.sleep)
    monkeypatch.setattr(ap, 'verify_final', Sim.verify)
    monkeypatch.setattr(ap, 'verify_official_close', Sim.verify)
    return Sim


async def test_start_to_start_40_rounds_with_transport_and_write_time(auction_sim):
    sim = auction_sim
    out = await ap.run_day(DAY, clock=sim.clock)
    assert out['rounds'] == 40 and sim.now == at('09:25:00')
    assert [r['started'] for r in sim.rounds] == [
        at('09:15:00') + timedelta(seconds=15*i) for i in range(40)]
    assert [len(batch) for _, batch in sim.calls] == [20,20,10]*40
    assert [c for _, batch in sim.calls[:3] for c in batch] == sim.codes
    assert sum(r['calls'] for r in sim.rounds) == 120
    detail = json.loads(sim.rounds[0]['per'])
    assert detail['600000']['batch_received_at'] == at('09:15:01.5').isoformat()
    assert detail['600040']['batch_received_at'] == at('09:15:04.5').isoformat()


async def test_rejected_quotes_retained_for_audit_but_not_archived(auction_sim):
    sim = auction_sim
    sim.now = at('09:16:00')
    sim.override = {'600000': {'t':at('15:00:00', PREV).isoformat()},
                    '600001': {'t':at('09:15:33').isoformat()},
                    '600002': {'p':0, 'v':0},
                    '600003': {'trade_status':'停牌'},
                    '600004': {'t':at('09:16:04').isoformat()},
                    '600005': {'t':at('09:16:00').isoformat()}}
    record = await ap.poll_round(DAY,sim.codes,{},1,15,clock=sim.clock,
                                 previous={'600005': at('09:16:00').isoformat()})
    values = json.loads(sim.rounds[0]['per'])
    assert len(values) == record['received_count'] == 50
    assert values['600003']['halted'] and values['600005']['repeated']
    assert values['600002']['zero_volume'] and values['600002']['values']['p'] == 0
    assert {r['code'] for r in sim.archived} == set(sim.codes[6:])


async def test_auction_cutoff_between_batches_and_no_late_repair(auction_sim):
    sim = auction_sim
    sim.now = at('09:24:59')
    await ap.run_day(DAY,clock=sim.clock)
    assert len(sim.calls) == 1 and not sim.archived
    assert sim.rounds[0]['timeout'] and len(json.loads(sim.rounds[0]['missing'])) == 30
    assert not await ap.poll_round(DAY,sim.codes,{},2,15,clock=sim.clock)
    assert len(sim.calls) == 1


async def test_rate_backoff_changes_next_start_without_retrying_same_batch(auction_sim):
    sim = auction_sim
    sim.denied = 3
    out = await ap.run_day(DAY,clock=sim.clock)
    assert out['backoff_count'] == 1
    assert [r['started'] for r in sim.rounds[:5]] == [
        at(t) for t in ['09:15:00','09:15:15','09:15:30','09:16:00','09:16:15']]
    assert [r['calls'] for r in sim.rounds[:5]] == [1,1,1,3,3]


async def test_dated_confirmed_halt_excludes_quote_without_changing_denominator(auction_sim, monkeypatch):
    sim = auction_sim
    stopped = sim.codes[1]
    stamp = at('09:14:59').isoformat()
    def evidence(day, now):
        return dict(status='partial',asof=stamp,items=[
            dict(code=stopped, halt_day=DAY, available_at=stamp),
            dict(code=sim.codes[2], halt_day=PREV, available_at=stamp),
            dict(code=sim.codes[3], halt_day=DAY, available_at=at('09:26:00').isoformat()),
            dict(code=sim.codes[4], reason='其他风险警示', available_at=stamp)])
    monkeypatch.setattr(ap.disclosure_guard,'screening',evidence)
    record = await ap.poll_round(DAY,sim.codes,{},1,15,clock=sim.clock)
    rows = json.loads(sim.rounds[0]['per'])
    assert len(rows) == record['received_count'] == record['fresh_priced_count'] == 50
    assert rows[stopped]['halted'] and not rows[stopped]['usable']
    assert rows[stopped]['halt_asof'] == stamp
    assert {r['code'] for r in sim.archived} == set(sim.codes) - {stopped}


async def test_backwards_or_future_source_does_not_move_watermark(auction_sim):
    sim = auction_sim
    previous = {code: at('09:15:02').isoformat() for code in sim.codes}
    sim.now = at('09:15:15')
    sim.override = {
        sim.codes[0]: dict(t=at('09:15:01').isoformat()),
        sim.codes[1]: dict(t=at('09:15:02').isoformat()),
        sim.codes[2]: dict(t=at('09:15:17').isoformat())}
    await ap.poll_round(DAY,sim.codes,{},2,15,clock=sim.clock,previous=previous)
    rows = json.loads(sim.rounds[0]['per'])
    assert rows[sim.codes[0]]['regressed'] and rows[sim.codes[1]]['repeated']
    assert not rows[sim.codes[2]]['source_advanced']
    assert {previous[c] for c in sim.codes[:3]} == {at('09:15:02').isoformat()}
    assert {r['code'] for r in sim.archived} == set(sim.codes[3:])
