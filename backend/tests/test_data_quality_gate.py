from datetime import date, timedelta
import json

from app.services.data_quality_gate import (candidate_buckets, check_drill, gate_path,
                                            instant, report_view, slots)

DAY = date(2026,12,10)
START = instant(DAY,9,30)
MINUTE = timedelta(minutes=1)


def primary(offset):
    at = START + offset * MINUTE
    return (at, at, 'market_snapshot_all')


def test_session_denominator_and_lunch():
    grid = slots(DAY)
    assert len(set(grid)) == 240 and grid[119].hour == 11 and grid[120].hour == 13
    assert grid[-1].strftime('%H:%M') == '14:59'


def test_two_distinct_source_stamps_span_three_minutes():
    rows = [primary(i) for i in (0,2,4)]
    result = candidate_buckets(DAY, START+5*MINUTE, rows)
    assert result['complete'] == 1 and result['forming'] == 0
    assert result['buckets'][0]['points'][0][0] == START.isoformat()
    assert candidate_buckets(DAY, START+5*MINUTE,[primary(i) for i in (0,1,2)])['forming'] == 1


def test_native_aligned_to_slot_preferred_without_double_vote():
    # End 09:31 and 09:30 floor identify the same real minute.
    native = (START+MINUTE, START+MINUTE, 'kline_history')
    samples = [native, primary(0),primary(4)]
    body = candidate_buckets(DAY, START+5*MINUTE, samples)
    assert body['complete'] == 1 and body['forming'] == 0
    assert [p[-1] for p in body['buckets'][0]['points']] == ['kline_history','market_snapshot_all']


def test_late_native_proves_historical_shape_only():
    late = [(START+i*MINUTE, START+timedelta(days=1), 'kline_history') for i in (1,3,5)]
    end = START+5*MINUTE
    r = candidate_buckets(DAY, end, late, audit_at=START+timedelta(days=1))
    assert r['missing'] == 1 and r['complete'] == 0 and r['late_only_complete'] == 1
    assert not r['buckets'][0]['points']
    assert len(r['buckets'][0]['later_points']) == 3
    assert candidate_buckets(DAY,end,late)['late_only_complete'] == 0


def test_drill_requires_real_full_three_minute_window_and_remote_recovery():
    keys=('page_nonblank','banner_and_lag','cooldown_calls_le_1','recovery_60s_4500')
    data=dict(day=str(DAY),checks=dict.fromkeys(keys,True), recovery_source='live_provider',remote_recovery_verified=True,
              cooldown_window_seconds=180,upstream_calls_during_cooldown=0,recovery_seconds=60,recovery_fresh_n=4500)
    assert check_drill(DAY,data)['pass']
    for change in [dict(day='2026-12-09'),dict(recovery_source='recorded_provider_packet'),
                   dict(remote_recovery_verified=False),dict(checks={}),dict(recovery_seconds=None),
                   dict(cooldown_window_seconds=179),dict(upstream_calls_during_cooldown=1)]:
        assert not check_drill(DAY,{**data,**change})['pass']


def test_unpublished_missing_does_not_pass(monkeypatch,tmp_path):
    monkeypatch.setenv('GUANMAI_GATE_ROOT',str(tmp_path))
    assert report_view(DAY)['days'] == [] and not report_view(DAY)['three_days_pass']
    gate_path(DAY).write_text(json.dumps({'anchor':str(DAY),'days':[]}))
    assert not report_view(DAY)['three_days_pass']


def test_exact_full_market_minute_thresholds_and_incomplete_day():
    from app.services.data_quality_gate import minute_checks
    rows = [{'minute': str(i), 'stored': (5000 if 2<=i<230 else 4999 if i>=230 else 0), 'fresh': 6000} for i in range(240)]
    for r in rows:
        r.update(canonical_observed=r['stored'],receipt_observed=0,repeat_rows=0,receipt_new_rows=0)
    a,c = minute_checks(rows, 5587, True, 114)
    assert a['pass'] and c['pass'] and c['pct_full_day']==95
    rows[2].update(stored=0, canonical_observed=0, fresh=4999)
    a,c = minute_checks(rows, 5587, True, 114)
    assert not a['pass'] and not c['pass'] and a['missing']==3 and c['minutes_5000']==227
    for checked,universe,sealed in [(rows[:120],5587,False),(rows[:239],5587,True),(rows,0,True)]:
        for metric in minute_checks(checked, universe, sealed, 0):
            assert not metric['pass']


def test_receipt_minute_and_repeat_never_increase_source_coverage():
    from app.services.data_quality_gate import minute_checks
    empty=dict(stored=0, fresh=0, canonical_observed=0, receipt_observed=0, repeat_rows=0, receipt_new_rows=0)
    rows=[dict(empty,minute='09:30',stored=5000,fresh=5000),
          dict(empty,minute='09:31',receipt_observed=4200,repeat_rows=4200),
          dict(empty,minute='09:32',canonical_observed=1),
          dict(empty,minute='09:33')]
    a,c=minute_checks(rows, 5587, False, 3)
    assert a['with_rows']==1 and a['missing_minutes']==['09:31','09:32','09:33']
    assert a['receipt_minutes_with_repeats']==a['receipt_minutes_only_repeats']==1
    assert a['repeat_rows']==4200 and a['source_minutes_with_rows']==1
    assert c['minutes_5000']==1 and not a['pass']


def test_native_end_received_seconds_late_counts_by_cutoff_but_next_day_cannot_pass():
    close=instant(DAY,15)
    tomorrow=START+timedelta(days=1)
    def minutes(offset,arrivals):
        return [(START+(offset+i)*MINUTE, receipt,'kline_history')
                for i,receipt in zip((1,3,5),arrivals)]
    first=minutes(0,[START+2*MINUTE, START+4*MINUTE, START+5*MINUTE+timedelta(seconds=1)])
    second=minutes(5,[close,close,close+timedelta(seconds=1)])
    third=minutes(10,[close,close,tomorrow])
    result=candidate_buckets(DAY,close,first+second+third,audit_at=tomorrow)
    assert result['complete']==0 and result['complete_by_cutoff']==1
    assert result['complete_after_cutoff_same_day']==1 and result['complete_only_later_day']==1
    b1,b2,b3=result['buckets'][:3]
    assert len(b1['points'])==2 and len(b1['cutoff_points'])==3
    assert b1['complete_by_cutoff'] and b2['complete_after_cutoff_same_day'] and b3['complete_only_later_day']
    assert not b2['complete_by_cutoff'] and not b3['complete_by_cutoff']


def test_observed_receipt_count_requires_persisted_valid_equity_rows(tmp_path):
    import os
    import sys
    from pathlib import Path
    import psycopg2
    import pytest
    if os.getenv('FUPAN_TEST_DB')!='1':
        pytest.skip('requires isolated database')
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tools'))
    try:
        from audit_data_gate import observed_receipts
    finally:
        sys.path.pop(0)
    from app.config import get_settings
    config=get_settings()
    with psycopg2.connect(host=config.pg_host,port=config.pg_port,user=config.pg_user,dbname=config.pg_database) as conn:
        with conn.cursor() as cur:
            cur.execute('CREATE TEMP TABLE wb_feed_receipt(evidence_id int,trade_date date,observed_at timestamptz,quality text)')
            cur.execute('CREATE TEMP TABLE wb_feed_observation(evidence_id int,code text,source_at timestamptz,quality text)')
            for id,quality in enumerate(['repeat','ok','failed','unqualified','ok','repeat']):
                cur.execute('INSERT INTO wb_feed_receipt VALUES (%s,%s,%s,%s)',(id,DAY,START+id*MINUTE,quality))
            cur.executemany('INSERT INTO wb_feed_observation VALUES (%s,%s,%s,%s)',[
                (0,'600198',START,'repeat'), (0,'999999',START,'ok'),(1,'600198',START+MINUTE,'ok'),
                (2,'600198',START,'ok'),(3,'600198',START,'ok'),(4,'600198',START,'invalid'),
                (5,'600198',START+6*MINUTE,'ok')])
            assert observed_receipts(cur,DAY,START+5*MINUTE,{'600198'})=={
                START:(1,1,0),START+MINUTE:(1,0,1)}

def test_gate_csv_and_matrix_have_the_same_verdict_and_denominators():
    import csv
    import io
    from app.services.data_quality_gate import buildGateRows, gate_csv
    checks = {'c': dict(minutes_5000=98, denominator=240, **{'pass': False}),
              'e': dict(daily_verified=5587, denominator=5587, verified_views=23,
                        candidate_views_tested=30, **{'pass': False})}
    rows = buildGateRows([dict(day='2026-12-10',checks=checks)])
    csv_rows = list(csv.reader(io.StringIO(gate_csv(rows))))[1:]
    for cell, row in zip(rows[0]['cells'], csv_rows, strict=True):
        assert row == ['2026-12-10', *(cell[k] for k in ('key','title','value','verdict','detail'))]
        assert cell['verdict'] == 'FAIL'
    assert '98/240' in csv_rows[0][3] and '排除 repeat / backfill' in csv_rows[0][-1]
    assert '5587/5587' in csv_rows[1][3] and '23/30' in csv_rows[1][3]
