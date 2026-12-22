"""Synthetic, database-free contract tests for source vs. receipt accounting."""
from datetime import date, timedelta, timezone
import json

import pytest

from diagnose_sampling_buckets import check, diagnose, save, verify

DAY = date(2026, 12, 11)
T = check.instant(DAY, 9, 30)
M = check.MINUTE
A, B = '000001', '600198'


def packet(n, start, source, at=None, q='ok', err=None):
    return n, start, at or start + timedelta(seconds=40), source, q, err, 0, 5000


def point(r, code=A, source=None, q='ok'):
    t = source or r[3]
    return r[0], r[2], r[4], r[3], code, t.replace(second=0, microsecond=0), t, q


def test_wide_source_has_no_automatic_same_minute_launch_requirement():
    # Slot zero arrived via a request launched in slot one. Slot one also has a failed attempt.
    p = packet(1, T+M, T)
    f = packet(2, T+M, None, q='failed', err='502')
    repeat = packet(3, T+2*M, T, q='repeat')
    failed = packet(4, T+3*M, None, q='failed', err='network_error')
    before_open = packet(5, T+4*M, T-M)
    market = {T:5000}
    report,tables = diagnose([A],T+5*M,{A},[p,f,repeat,failed,before_open],
                             [point(p),point(repeat),point(before_open)],{},market)
    assert report['attempts']['total']==5
    assert report['sampled_minutes']['count']==1
    assert report['launch_minutes']=={'no_start_receipt':1,'ok':2,'repeat':1,'failed':1}
    assert report['narrow_minutes_by_launch']=={'ok':2,'repeat':1,'failed:network_error':1}
    assert tables['minutes'][0]['attempted_ids']==''
    assert tables['minutes'][0]['watermark_ids']=='1'
    assert tables['minutes'][1]['errors']=='502'
    assert tables['buckets'][0]['outcome']=='under_four_wide_minutes'
    assert tables['buckets'][0]['missing_to_four']==3


def test_cross_stamp_delay_duplicate_and_quality_replay():
    ps = [packet(i,T+i*M,T+i*M) for i in range(3)]
    slow = packet(4,T+3*M,T+3*M,T+5*M+timedelta(seconds=18))
    slower = packet(5,T+3*M,T+3*M,T+6*M)
    late = packet(6,T+4*M,T+4*M,T+8*M)
    people = [*ps,slow,slower,late]
    rows = [point(r) for r in reversed(people)]
    rows.extend([point(ps[0],B,q='repeat'),point(ps[1],B,q='invalid'),point(ps[2],B,T)])
    storage = {(B,T+4*M):'backfill',(B,T+3*M):'repeat'}
    market = {T+i*M:5000 for i in range(4)}
    report,tables=diagnose([A,B],T+7*M,{A,B},people,rows,storage,market)
    assert [r['count'] for r in report['complete_by_delay_seconds'].values()]==[0,0,1,1]
    assert report['attempts']['total']==5
    assert report['buckets_by_outcome']=={'complete':1,'individual_shortfall':1}
    assert tables['buckets'][1]['sampled']==1
    assert tables['cells'][1]['outcome']=='ok'  # Another successful later packet won over repeat.
    assert tables['cells'][3]['outcome']=='wide_invalid'
    assert tables['cells'][5]['outcome']=='wide_other_minute'
    assert tables['cells'][7]['outcome']=='wide_no_matching_observation'
    assert tables['cells'][6]['evidence_id']==4
    assert tables['cells'][9]['stored']=='backfill'
    assert tables['cells'][9]['outcome']!='ok'


def test_close_after_lunch_not_joined_or_backfilled():
    lunch=check.instant(DAY,11,30)
    afternoon=check.instant(DAY,13)
    start=packet(1,lunch,lunch)
    later=packet(2,afternoon,afternoon)
    report,tables=diagnose([A],afternoon+5*M,{A},[start,later],[point(start),point(later)],{}, {})
    assert report['attempts']['total']==1
    assert tables['windows'][23]['end']=='11:30'
    assert tables['windows'][24]['start']=='13:00'
    assert len(tables['minutes'])==125
    assert tables['buckets'][-1]['sampled']==1
    assert report['complete_by_delay_seconds']['120']['denominator']==24


def test_naive_utc_handling_never_changes_minute_labels_or_reclassifies_roster():
    p=packet(1,T.astimezone(timezone.utc),T.astimezone(timezone.utc))
    report,tables=diagnose([B],T+M,{A},[p],[point(p,B)],{}, {})
    assert report['outside_roster']==[B]
    assert report['sample_minutes_by_evidence']=={'outside_roster':1}
    assert tables['attempts'][0]['started'].startswith('09:30')
    assert report['complete']['denominator']==0
    with pytest.raises(ValueError):
        diagnose([B],T+M,set(),[],[],{}, {})


def test_baseline_verification_catches_bucket_change_when_aggregate_matches(tmp_path):
    p=packet(1,T,T)
    r,t=diagnose([A],T+5*M,{A},[p],[point(p)],{}, {})
    r.update(roster_count=1,roster_at=T.isoformat())
    _,raw=check.summarize([A],T+5*M,{(A,T):p[2]}, {}, {}, {A})
    path=check.save(tmp_path,r,raw)
    assert verify(r,t,path)==1
    target=save(tmp_path,r,t)
    assert json.loads(target.read_text())['attempts']['total']==1
    t['buckets'][0]['sampled']=2
    with pytest.raises(ValueError,match='sampled'):
        verify(r,t,path)


def test_invalid_batch_and_old_source_never_count_in_early_window():
    p=packet(1,T,T,q='repeat')
    q=packet(2,T+M,T+M)
    rows=[point(p),point(q,q='repeat'),point(q,B,T+3*M)]
    r,t=diagnose([A,B],T+5*M,{A,B},[p,q],rows,{}, {T:5000,T+M:5000})
    assert r['sampled_minutes']['count']==0
    assert r['sample_minutes_by_evidence']['wide_repeat']==1
    assert len(t['buckets'])==2


def test_meter_classifies_unobserved_logical_starts_without_backdating(tmp_path):
    from diagnose_sampling_buckets import add_meter
    import sqlite3
    path = tmp_path/'budget.sqlite3'
    r,t = diagnose([A],T+2*M,{A},[],[],{},{T:5000})
    add_meter(r,t,path)
    assert not path.exists()
    assert r['meter']['status']=='unverified'
    connection = sqlite3.connect(path)
    with connection:
        connection.execute('create table gateway_meter (id integer, since text)')
        connection.execute('create table gateway_attempts(day text, minute int, api text, n int)')
        connection.execute('insert into gateway_meter values (1,?)', (T.isoformat(),))
        connection.executemany('insert into gateway_attempts values (?,?,?,?)', [
            (str(DAY),570,'market_snapshot_all',1), (str(DAY),570,'market_quote_all',1),
            (str(DAY),571,'market_quote',5), (str(DAY),572,'market_snapshot_all',1),
            (str(DAY),700,'market_quote_all',1), ('2026-12-09',571,'market_quote_all',1)])
    connection.close()
    add_meter(r,t,path)
    assert r['meter']['session']==dict(minutes=2,primary=1,standby=1,other=5,primary_minutes=1,
            snapshot_minutes=1,no_transport=['09:31'],with_transport_no_receipt_start=1)
    assert r['meter']['under_5000']['minutes']==1
    assert t['minutes'][0]['starts']==0
    assert r['sampled_minutes']['count']==0
