from app.services.portfolio_research import quantity,fee,simulate
D=['2025-01-06','2025-01-07','2025-01-08','2025-01-09']
def bar(c=10,pc=10,v=100):return dict(o=c,h=c+.1,l=c-.1,c=c,pc=pc,v=v)
def candidate(code='000001',day=D[0]):return dict(code=code,day=day,score=1,entry_price=10)
def test_lots_and_fees_never_overspend():
 for code in ('000001','688001'):
  q=quantity(code,10,20000)
  assert q*10+fee(q*10)<=20000
  assert q>=200 if code.startswith('688') else q%100==0
 assert quantity('688001',100,19999)==0
 assert fee(1000,True)==5.51

def test_t1_and_fee_loss_at_flat_price():
 r=simulate([candidate()],{'000001':{d:bar() for d in D}},D,D[0],D[-1],1)
 assert r['trades'][0]['exit']==D[1] and r['return_pct']<0 and r['complete']
 assert all(x['cash']>=0 for x in r['curve'])

def test_closing_proceeds_cannot_fund_same_morning():
 rows=[candidate(f'00000{i}') for i in range(1,6)]+[candidate('000006',D[1])]
 r=simulate(rows,{f'00000{i}':{d:bar() for d in D} for i in range(1,7)},D,D[0],D[-1],1)
 assert r['skips']['position_limit']==1 and r['closed']==5

def test_missing_and_adjustment_preserve_unresolved_position():
 for data in ({D[0]:bar(),D[2]:bar(),D[3]:bar()},{d:bar(pc=9 if d==D[1] else 10) for d in D}):
  r=simulate([candidate()],{'000001':data},D,D[0],D[-1],1)
  assert not r['complete'] and r['open_positions']==1 and r['closed']==0

def test_limit_down_exit_defers_and_does_not_disappear():
 b={d:bar() for d in D};b[D[1]]=bar(9,10);b[D[2]]=bar(9.2,9);b[D[3]]=bar(9.2,9.2)
 r=simulate([candidate()],{'000001':b},D,D[0],D[-1],1)
 assert r['trades'][0]['exit']==D[2] and r['problems']['exit_deferred_limit_or_suspension']==1


def test_two_session_exit_uses_trading_calendar_not_calendar_days():
 days=['2025-01-10','2025-01-13','2025-01-14','2025-01-15']
 r=simulate([candidate(day=days[0])],{'000001':{d:bar() for d in days}},days,days[0],days[-1],2)
 assert r['trades'][0]['exit']=='2025-01-14'


def test_close_signal_exits_next_session_not_same_day():
 days=[f'2025-01-{i:02}' for i in range(1,9)]
 bs={d:bar() for d in days};bs[days[2]]=bar(9.4,10);bs[days[3]]=bar(9.3,9.4)
 r=simulate([candidate(day=days[2])],{'000001':bs},days,days[2],days[-1],3,exit_rule='ma5')
 assert r['trades'][0]['exit']==days[3]
 assert r['trades'][0]['reason']=='close_loss_5'

def test_strength_rule_and_causal_trailing_stop():
 from app.services.portfolio_research import exit_signal
 assert exit_signal(12,10,12,11,4,'ma5_trail8') is None
 assert exit_signal(11,10,12,10.5,4,'ma5_trail8')=='close_giveback_8'
 assert exit_signal(11,10,12,10.5,4,'ma5') is None
 assert exit_signal(11,10,12,11.5,4,'ma5')=='close_below_ma5'


def test_known_days_blocks_unreceived_exit_and_mark():
    # Reviewer counter-example: buy 6/15, limit-down 6/16 cannot sell, cutoff
    # 6/16 15:35 with receipts only for 15/16. The full calendar/bars/end run
    # past the cutoff, but the 6/17 exit must NOT execute (event+knowledge).
    from datetime import datetime, timezone, timedelta
    from app.services.strict_replay import parse_asof
    cal = ['2026-06-15', '2026-06-16', '2026-06-17']
    cutoff = parse_asof('2026-06-16T15:35:00+08:00')
    bars = {'600777': {cal[0]: dict(o=10., h=10.5, l=9.8, c=10., pc=10., v=1000.),
                       cal[1]: dict(o=9., h=9., l=9., c=9., pc=10., v=1000.),
                       cal[2]: dict(o=9.4, h=9.9, l=9.2, c=9.8, pc=9., v=1000.)}}
    cand = [dict(day=cal[0], code='600777', score=10., entry_price=10.)]
    known = {cal[0]: {'600777'}, cal[1]: {'600777'}}
    early = simulate(cand, bars, cal, cal[0], cal[-1], 1, as_of=cutoff, known_days=known)
    assert early['trades'] == [] and early['open_positions'] == 1
    assert early['complete'] is False
    assert early['problems']['exit_deferred_limit_or_suspension'] == 1
    # The last known mark is 6/16's close; 6/17 never marks or exits.
    assert early['curve'][-1]['positions'] == 1
    late = simulate(cand, bars, cal, cal[0], cal[-1], 1,
                    as_of=parse_asof(cal[2] + 'T15:35:00+08:00'),
                    known_days={d: {'600777'} for d in cal})
    assert [t['exit'] for t in late['trades']] == [cal[2]] and late['complete']


def test_known_days_per_code_not_global():
    # A receipt for ANOTHER code on the exit day must not make this code's
    # unreceived bar executable (day->codes, not day->bool).
    from app.services.strict_replay import parse_asof
    cal = ['2026-06-15', '2026-06-16', '2026-06-17']
    bars = {c: {d: dict(o=10., h=10.2, l=9.9, c=10.1, pc=10., v=100.) for d in cal}
            for c in ('000001', '000002')}
    cand = [dict(day=cal[0], code='000001', score=10., entry_price=10.)]
    known = {cal[0]: {'000001', '000002'}, cal[1]: {'000002'}, cal[2]: {'000002'}}
    r = simulate(cand, bars, cal, cal[0], cal[-1], 1,
                 as_of=parse_asof(cal[2] + 'T15:35:00+08:00'), known_days=known)
    assert r['trades'] == [] and r['open_positions'] == 1
    assert r['problems']['unreceived_mark_open'] >= 1 and not r['complete']


def test_ma_window_never_uses_unreceived_closes():
    # MA5 constituents must each be known for THIS code at the deadline.
    # Entry cal[4] (the window cal[0..4] is already complete at entry),
    # due cal[11]. Flat closes == ma -> no signal, exit at due cal[11].
    # Removing cal[2] breaks the window at cal[6] (preceding cal[2..6]):
    # the average must NOT be computed from the unreceived close;
    # ma_data_missing fires there and the exit executes cal[7]. The gap day
    # cal[2] precedes entry, so it never marks the position itself.
    from app.services.strict_replay import parse_asof
    cal = [f'2026-06-{d:02d}' for d in range(1, 13)]
    code = '000001'
    bars = {code: {d: dict(o=10., h=10.2, l=9.9, c=10., pc=10., v=100.) for d in cal}}
    cand = [dict(day=cal[4], code=code, score=10., entry_price=10.)]
    cutoff = parse_asof(cal[-1] + 'T15:35:00+08:00')
    full = simulate(cand, bars, cal, cal[0], cal[-1], 7, exit_rule='ma5',
                    as_of=cutoff, known_days={d: {code} for d in cal})
    assert full['trades'][0]['exit'] == cal[11]
    assert full['trades'][0]['reason'] == 'fixed_deadline'
    gap = simulate(cand, bars, cal, cal[0], cal[-1], 7, exit_rule='ma5',
                   as_of=cutoff, known_days={d: {code} for d in cal if d != cal[2]})
    assert gap['trades'][0]['reason'] == 'ma_data_missing'
    assert gap['trades'][0]['exit'] == cal[7]
    # A future close beyond the cutoff can never feed the window or execute:
    # the bar exists but the day is past as_of, so no exit there.
    cal2 = cal + ['2026-06-15']
    bars2 = {code: dict(bars[code], **{'2026-06-15': dict(o=10., h=10.2, l=9.9, c=10., pc=10., v=100.)})}
    fut = simulate(cand, bars2, cal2, cal2[0], cal2[-1], 7, exit_rule='ma5',
                   as_of=cutoff, known_days={d: {code} for d in cal})
    assert fut['trades'] == full['trades']          # future day changed nothing
    # An OPEN position at the cutoff stays open past it: no future mark/exit.
    open_cand = [dict(day=cal[5], code=code, score=10., entry_price=10.)]  # due cal[12] > cutoff day
    deferred = simulate(open_cand, bars2, cal2, cal2[0], cal2[-1], 7, exit_rule='ma5',
                        as_of=cutoff, known_days={d: {code} for d in cal})
    assert deferred['trades'] == [] and deferred['open_positions'] == 1
    assert deferred['complete'] is False
    assert deferred['problems'].get('beyond_asof_open', 0) >= 1
