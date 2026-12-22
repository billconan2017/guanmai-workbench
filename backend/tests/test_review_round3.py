"""Round-3 regressions: borrowed qualified bucket, terminal freeze, structured gaps.

Covers the rework-5299a47 findings:
1b  A newer missing/incomplete bucket must not veto an earlier qualified bucket;
    the borrow instant is recorded and downstream fresh-quote/risk stay independent.
T   An expired terminal verdict (10:00 no-data or the 11:30 window close)
    never flips back to confirmed/waiting in later rounds. 11:25 is
    refresh/snapshot only (owner ruling 2026-12-12): judgeable candidates
    keep being evaluated under the original rules until 11:30.
R   The read-only replay passes packet.fallback_days and keeps structured
    missing_bars on every gap verdict.
"""
import inspect
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services import dynamic_entry, paper_account

SH = ZoneInfo('Asia/Shanghai')
DAY = '2026-12-11'


def at(t):
    return datetime.fromisoformat(DAY + 'T' + t + ':00').replace(tzinfo=SH)


def bar(t, o, c, v, **kw):
    s = at(t)
    row = dict(t=s.strftime('%Y-%m-%d %H:%M:%S'), source='wb_market_minute', execution_local=True,
               observed_at=s + timedelta(seconds=1), source_at=s - timedelta(minutes=1), quality='ok',
               complete=True, data_bucket={'complete': True, 'sampled_minutes': 5, 'points': []},
               volume_basis='sampled_counter', o=o, h=c + .01, l=o - .01, c=c, v=v, sf=0, missing_minutes=[])
    row.update(kw)
    return row


FULL = [bar('09:35', 10, 10.03, 100), bar('09:40', 10.03, 10.08, 100),
        bar('09:45', 10.08, 10.12, 100), bar('09:50', 10.12, 10.18, 150)]
SPARSE = dict(bar('09:55', 10.18, 10.20, 100), quality='gappy', complete=False,
              data_bucket={'complete': False, 'sampled_minutes': 2, 'points': []},
              missing_minutes=['09:51', '09:52', '09:53'])


def test_borrow_when_latest_bucket_absent():
    g = dynamic_entry.signal(FULL, at('09:55'))
    assert g['state'] == 'confirmed' and g['setup'] == 'breakout'
    assert g['bar']['t'] == '2026-12-11 09:50:00'
    b = g['borrowed_bucket']
    assert b['used_bar'] == g['bar']['t'] and b['evaluated_at'] == at('09:55').isoformat()
    assert b['latest_complete'] is False and b['boundary_bucket'] == '2026-12-11 09:55:00'
    assert b['missing_minutes'] == ['09:50', '09:51', '09:52', '09:53', '09:54']


def test_borrow_when_latest_bucket_partial():
    g = dynamic_entry.signal(FULL + [SPARSE], at('09:56'))
    assert g['state'] == 'confirmed' and g['setup'] == 'breakout'
    assert g['bar']['t'] == '2026-12-11 09:50:00'
    b = g['borrowed_bucket']
    assert b['latest_bucket'] == '2026-12-11 09:55:00'
    assert b['missing_minutes'] == ['09:51', '09:52', '09:53']
    assert b['evaluated_at'] == at('09:56').isoformat()


def test_no_borrow_record_when_latest_is_the_qualified_bucket():
    g = dynamic_entry.signal(FULL, at('09:51'))
    assert g['state'] == 'confirmed'
    assert 'borrowed_bucket' not in g


def test_missing_all_buckets_reports_structured_gaps():
    g = dynamic_entry.signal([], at('09:55'))
    assert g['state'] == 'waiting' and g['issue'] == 'missing_bars'
    assert g['missing_bars'] == ['09:50', '09:51', '09:52', '09:53', '09:54']


def test_partial_bucket_without_qualified_reports_structured_gaps():
    g = dynamic_entry.signal([SPARSE], at('09:56'))
    assert g['state'] == 'waiting' and g['issue'] == 'missing_bars'
    assert g['missing_bars'] == ['09:51', '09:52', '09:53']
    assert g['bar']['t'] == '2026-12-11 09:55:00'


def test_borrowed_bucket_does_not_relax_fresh_quote():
    # signal() confirms the shape on the borrowed bucket only; paper_account
    # still demands a quote observed within 120s. A stale quote is rejected
    # even though the borrowed bucket confirms.
    s = paper_account.initial(at('09:00'))
    s['rules'].update(version=dynamic_entry.VERSION, effective_at=at('09:00').isoformat())
    cand = dict(id=901, code='600001', name='测试', strategy=dynamic_entry.STRATEGY, trade_date=DAY,
                created_at=at('09:30'), evidence=dict(previous_date='2026-12-10',
                source_frozen_at='2026-12-10T17:20:00+08:00', opening_eligible=False))
    assert dynamic_entry.signal(FULL, at('09:55'))['state'] == 'confirmed'
    room = dict(minutes=FULL, minutes1=[], minutes_observed_at=at('09:55').isoformat(),
                quote=dict(t=DAY + ' 09:50:00', p=10.19, yc=10, pc=1.9, v=100, h=10.22, l=10.05),
                limits=[dict(t=DAY, h=11, l=9)], sector=dict(allowed=True))
    s, r = paper_account.advance(s, at('09:55'), [DAY], [cand], {'600001': room}, dict(allowed=True))
    dec = r['decisions'][0]
    assert dec['state'] != 'bought'
    assert dec['reason'] == '缺少两分钟内的同日行情'


def _late_candidate():
    return dict(id=902, code='600002', name='测试', strategy=dynamic_entry.STRATEGY, trade_date=DAY,
                created_at=at('09:30'), evidence=dict(previous_date='2026-12-10',
                source_frozen_at='2026-12-10T17:20:00+08:00', opening_eligible=False))


def _room(t, bars, p=10.36):
    return dict(minutes=bars, minutes1=[], minutes_observed_at=at(t).isoformat(),
                quote=dict(t=DAY + ' ' + t + ':00', p=p, yc=10, pc=(p / 10 - 1) * 100, v=100, h=p + .04, l=p - .4),
                limits=[dict(t=DAY, h=11, l=9)], sector=dict(allowed=True))


def test_1125_refresh_keeps_evaluating_until_1130_close():
    # Owner ruling 2026-12-12: 11:25 must NOT freeze a judgeable candidate.
    # Weak at 11:25 -> waiting; the real 11:27:55-style strong bucket still
    # confirms under the original rules; the 11:30 close absorbs the verdict.
    s = paper_account.initial(at('09:00'))
    s['rules'].update(version=dynamic_entry.VERSION, effective_at=at('09:00').isoformat())
    cand = _late_candidate()
    # One complete-but-weak bucket 11:10..11:14 (label 11:15): judgeable data,
    # shape not strong -> waiting, and 11:25 must not freeze it.
    weak = [bar('11:15', 10.20, 10.21, 100)]
    s, r1 = paper_account.advance(s, at('11:25'), [DAY], [cand], {'600002': _room('11:25', weak)}, dict(allowed=True))
    assert r1['decisions'][0]['state'] == 'waiting'
    assert 'terminal_at' not in s['gates']['902']
    strong = [bar('11:10', 10, 10.03, 100), bar('11:15', 10.03, 10.08, 100),
              bar('11:20', 10.08, 10.12, 100), bar('11:25', 10.12, 10.18, 150)]
    room2 = _room('11:27:55', strong, p=10.19)   # within 1% of the 10.18 confirm close
    s, r2 = paper_account.advance(s, at('11:27:55'), [DAY], [cand], {'600002': room2}, dict(allowed=True))
    assert r2['decisions'][0]['state'] == 'bought'      # original rules, no threshold change
    assert s['orders'] and s['orders'][-1]['side'] == 'buy'
    # Already bought: later rounds replay processed, terminal never flips.
    s, r3 = paper_account.advance(s, at('11:30'), [DAY], [cand], {'600002': _room('11:30', strong)}, dict(allowed=True))
    assert r3['decisions'][0]['state'] == 'processed'


def test_1130_close_absorbs_unconfirmed_and_missed_tick():
    s = paper_account.initial(at('09:00'))
    s['rules'].update(version=dynamic_entry.VERSION, effective_at=at('09:00').isoformat())
    cand = _late_candidate()
    weak = [bar('11:15', 10.20, 10.21, 100)]
    # 11:24 waiting, scheduler skips every tick until the first >= 11:30 round.
    s, r1 = paper_account.advance(s, at('11:24'), [DAY], [cand], {'600002': _room('11:24', weak)}, dict(allowed=True))
    assert r1['decisions'][0]['state'] == 'waiting'
    s, r2 = paper_account.advance(s, at('11:30'), [DAY], [cand], {'600002': _room('11:30', weak)}, dict(allowed=True))
    d = r2['decisions'][0]
    assert d['state'] == 'expired' and d['terminal_at'] == at('11:30').isoformat()
    assert s['gates']['902']['state'] == 'expired'
    term = s['gates']['902']['terminal_at']
    # Late strong data must not resurrect the closed day.
    strong = [bar('11:10', 10, 10.03, 100), bar('11:15', 10.03, 10.08, 100),
              bar('11:20', 10.08, 10.12, 100), bar('11:25', 10.12, 10.18, 150)]
    for t in ('11:31', '13:00'):
        s, r = paper_account.advance(s, at(t), [DAY], [cand], {'600002': _room(t, strong)}, dict(allowed=True))
        d = r['decisions'][0]
        assert d['state'] == 'expired' and d['terminal_at'] == term


def test_1130_close_keeps_prior_confirmed_not_flipped():
    # Confirmed at 11:29 (last morning round), no tick before 11:30: the
    # actual confirmed terminal is absorbed, never rewritten to expired.
    s = paper_account.initial(at('09:00'))
    s['rules'].update(version=dynamic_entry.VERSION, effective_at=at('09:00').isoformat())
    cand = _late_candidate()
    strong = [bar('11:10', 10, 10.03, 100), bar('11:15', 10.03, 10.08, 100),
              bar('11:20', 10.08, 10.12, 100), bar('11:25', 10.12, 10.18, 150)]
    # stale quote keeps it confirmed-but-unbought at 11:29
    room = _room('11:29', strong)
    room['quote'] = dict(t=DAY + ' 11:20:00', p=10.19, yc=10, pc=1.9, v=100, h=10.22, l=10.05)
    # market breadth fails: gate confirms, account never buys -> the actual
    # terminal at the close must stay confirmed, not flip to expired.
    s, r1 = paper_account.advance(s, at('11:29'), [DAY], [cand], {'600002': room},
                                  dict(allowed=False, reason='市场上涨占比不足35%'))
    assert s['gates']['902']['state'] == 'confirmed'
    assert r1['decisions'][0]['state'] == 'risk'
    s, r2 = paper_account.advance(s, at('11:30'), [DAY], [cand], {'600002': _room('11:30', strong)}, dict(allowed=True))
    d = r2['decisions'][0]
    assert d['state'] == 'confirmed' and d.get('window_closed')
    assert d['terminal_at'] == at('11:29').isoformat()


def test_1000_nodata_expiry_never_flips():
    s = paper_account.initial(at('09:00'))
    s['rules'].update(version=dynamic_entry.VERSION, effective_at=at('09:00').isoformat())
    cand = _late_candidate()
    s, r = paper_account.advance(s, at('10:00'), [DAY], [cand], {'600002': _room('10:00', [])}, dict(allowed=True))
    assert r['decisions'][0]['state'] == 'expired'
    assert s['gates']['902']['missing_bars']
    strong = FULL + [bar('09:55', 10.18, 10.2, 120), bar('10:00', 10.2, 10.24, 160)]
    s, r = paper_account.advance(s, at('10:05'), [DAY], [cand], {'600002': _room('10:05', strong)}, dict(allowed=True))
    assert r['decisions'][0]['state'] == 'expired'


def test_replay_passes_fallback_days_and_keeps_structured_gaps():
    from pathlib import Path
    src = Path(__file__).resolve().parents[2] / 'scripts' / 'replay_dynamic_20261211.py'
    code = src.read_text()
    assert "fallback_days=packet.get('fallback_days')" in code
    assert 'stored_calendar()' in code
    # terminal freeze present in the replay loop
    assert "final.get('terminal_at')" in code


def test_paper_account_freeze_before_signal_evaluation():
    # the frozen-terminal guard must run for every dynamic round, keyed on the
    # persisted gate, not on the fresh signal verdict
    src = inspect.getsource(paper_account.advance)
    i_frozen = src.find("frozen.get('terminal_at')")
    i_signal = src.find('signal_trace.update')
    assert 0 < i_frozen < i_signal


# ---- round-4: terminal absorption ordering + PIT gap minutes ----

def test_replay_absorbs_terminal_before_recomputing_gate():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / 'scripts' / 'replay_dynamic_20261211.py').read_text()
    i_absorb = src.find("if final and final.get('state') in ('expired', 'confirmed') and final.get('terminal_at'):")
    i_gate = src.find('gate = dynamic_entry.signal(')
    assert 0 < i_absorb < i_gate, 'frozen terminal must be replayed before any gate recomputation'
    # every trail entry of a terminal verdict carries terminal_at
    assert src.count("terminal_at=final['terminal_at']") >= 2


def test_replay_absorbs_at_1130_close_not_1125():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / 'scripts' / 'replay_dynamic_20261211.py').read_text()
    assert "elif hm >= '11:30':" in src
    assert "hm >= '11:25'" not in src, '11:25 pre-close freeze must be gone'
    # the close absorbs the actual pre-close verdict: confirmed stays
    # confirmed, everything else expires with its real reason
    i_close = src.find("elif hm >= '11:30':")
    i_confirmed = src.find("if final and final.get('state') == 'confirmed':", i_close)
    i_else = src.find('else:', i_confirmed)
    assert 0 < i_close < i_confirmed < i_else


def test_window_gaps_never_claims_unelapsed_minute():
    from app.services.minute_diagnostics import window_gaps
    # Half-open buckets: at the boundary instant 09:35:00 the bucket
    # [09:30,09:35) just closed; 09:30..09:34 are elapsed, the in-progress
    # minute 09:35 belongs to the 09:40 bucket and is never claimed.
    assert window_gaps([], at('09:35')) == ['09:30', '09:31', '09:32', '09:33', '09:34']
    assert window_gaps([], at('09:36')) == ['09:30', '09:31', '09:32', '09:33', '09:34']


def test_absent_boundary_bucket_borrow_names_five_start_minutes():
    g = dynamic_entry.signal(FULL, at('09:55:30'))
    b = g['borrowed_bucket']
    assert b['missing_minutes'] == ['09:50', '09:51', '09:52', '09:53', '09:54']
    assert b['boundary_bucket'] == '2026-12-11 09:55:00'


def test_1000_expiry_gaps_are_pit_only():
    s = paper_account.initial(at('09:00'))
    s['rules'].update(version=dynamic_entry.VERSION, effective_at=at('09:00').isoformat())
    cand = _late_candidate()
    s, r = paper_account.advance(s, at('10:00'), [DAY], [cand], {'600002': _room('10:00', [])}, dict(allowed=True))
    assert r['decisions'][0]['state'] == 'expired'
    gaps = s['gates']['902']['missing_bars']
    assert gaps and all(g <= '10:00' for g in gaps), gaps
