from copy import deepcopy
from datetime import timedelta

from app.services import dynamic_entry as signal, minute_bars as bars, paper_account as account
from app.services.data_evidence import quote_time
from test_market_minute_bars import DAY, at, observation
from test_dynamic_entry import setup as paper_setup, at as decision_at


def rows():
    return [observation('09:25',cum=99),
            *[observation(f'09:{minute:02}',price=10+.01*i,cum=v)
              for i,(minute,v) in enumerate(zip(range(30,35),(100,101,102,105,108)))] ]


def native(hm,seen='09:35:30',v=18):
    t=at(hm)
    return dict(t=t.strftime('%Y-%m-%d %H:%M:%S'),o=10,h=10.3,l=9.99,c=10.24,v=v,
                amount=1020*v,quality='calibrated',source='kline_latest',source_at=t.isoformat(),observed_at=at(seen).isoformat())


def test_closed_minutes_at_0933_three_candles_are_not_four_independent_volumes():
    one=bars.one_minute_rows(rows(),[],DAY,at('09:33'))
    assert [b['t'][-8:] for b in one]==['09:31:00','09:32:00','09:33:00']
    pre=signal.pre_signal(one,at('09:33'))
    assert pre['bar_count']==3 and not pre['matched'] and pre['volume_ratio'] is None
    one=bars.one_minute_rows(rows(),[],DAY,at('09:34'))
    gate=signal.signal([],at('09:34'),minutes1=one)
    assert gate['state']==gate['level']=='pre' and gate['bar_count']==4 and gate['pre_signal']['volume_ratio']==3
    assert signal.pre_signal(one,at('09:35:30'))['matched']
    assert not signal.pre_signal(one,at('09:35:31'))['matched']
    weak=deepcopy(one)
    weak[-2]['c']=weak[-2]['o']
    assert not signal.pre_signal(weak,at('09:34'))['matched']


def test_calibration_asof_same_minute_priority_and_volume_units():
    original=rows()
    late=native('09:34','09:34:45')
    local=bars.one_minute_rows(original,[late],DAY,at('09:34:20'))
    assert local[-1]['source']=='wb_market_minute'
    new=bars.one_minute_rows(original,[late],DAY,at('09:34:48'))
    assert new[-1]['c']==10.24 and new[-1]['volume_basis']=='native_lots'
    assert not signal.pre_signal(new,at('09:34:48'))['matched']
    assert signal.pre_signal(new,at('09:34:48'))['reason']=='四根分钟成交量口径不同'
    reset=original[:]
    reset[-2]={**reset[-2],'volume':0}
    one=bars.one_minute_rows(reset,[],DAY,at('09:34'))
    assert one[-1]['v']==0 and 'v' in one[-1]['counter_resets']
    assert not signal.pre_signal(one,at('09:34'))['matched']
    assert not bars.one_minute_rows([], [dict(late,observed_at=at('09:33:59').isoformat())],DAY,at('09:34:48'))


def test_five_prefers_calibrated_shape_and_uses_only_measurable_volume():
    n=[native(f'09:{minute:02}') for minute in range(31,36)]
    sampled=bars.aggregate(rows(),DAY,at('09:36'))
    one=bars.one_minute_rows(rows(),n,DAY,at('09:36'))
    real,=bars.five_from_minutes(sampled,one,DAY,at('09:36'))
    assert (real['v'],real['volume_basis'],real['quality'],real['source'])==(90,'native_lots','ok','calibrated_1m')
    mixed=bars.one_minute_rows(rows(),n[:2],DAY,at('09:36'))
    partial,=bars.five_from_minutes(sampled,mixed,DAY,at('09:36'))
    assert partial['v']==sampled[0]['v'] and partial['volume_basis']=='sampled_counter'
    assert partial['source']=='sampled_calibrated_1m' and partial['calibrated_minutes']==2
    short=bars.one_minute_rows([],n[:3],DAY,at('09:36'))
    gappy,=bars.five_from_minutes([],short,DAY,at('09:36'))
    assert gappy['quality']=='gappy' and gappy['missing_minutes']==['09:33','09:34'] and gappy['v'] is None


def test_pre_never_places_order_and_cannot_replace_confirmed():
    state,candidate,packets=paper_setup()
    day=candidate['trade_date']
    at_=decision_at('11:01')
    points=[]
    for i in (3,2,1,0):
        t=at_-timedelta(minutes=i)
        points.append(dict(t=t.isoformat(),observed_at=t.isoformat(),source_at=t.isoformat(),
                           o=10,c=10.1,l=9.95,h=10.15,quality='calibrated',source='kline_latest',
                           volume_basis='native_lots',v=200 if i==0 else 100))
    packet=packets[candidate['code']]
    packet.update(minutes1=points)
    with_both,_=account.advance(state,at_,[day],[candidate],packets,dict(allowed=True))
    assert len(with_both['orders'])==1 and with_both['gates']['701']['level']=='confirmed'
    packet['minutes']=[]
    waiting,session=account.advance(state,at_,[day],[candidate],packets,dict(allowed=True))
    assert waiting['orders']==[] and waiting['gates']['701']['state']=='pre' and session['confirmed']==0
    decision=session['decisions'][0]
    assert decision['signal_level']=='pre' and decision['signal_inputs_asof']==packet['minutes_observed_at']

def test_observation_only_pre_in_both_sessions_closing_minute_and_delayed_revisions():
    def candles(end):
        stamp=at(end)
        return [{**native((stamp-timedelta(minutes=i)).strftime('%H:%M'),
                          (stamp+timedelta(seconds=25)).strftime('%H:%M:%S'),200 if i==0 else 100),
                 'volume_basis':'native_lots'} for i in (3,2,1,0)]
    morning=candles('11:30')
    assert not signal.pre_signal(morning,at('11:30:24'))['matched']
    assert signal.pre_signal(morning,at('11:30:55'))['matched']
    assert not signal.pre_signal(morning,at('11:31'))['matched']
    assert not signal.pre_signal(morning,at('12:00'))['matched']
    afternoon=candles('13:04')
    assert not signal.pre_signal(morning+afternoon[2:],at('13:04:33'))['matched']
    assert not signal.pre_signal(afternoon[:2]+afternoon[3:],at('13:04:44'))['matched']
    gate=signal.signal([],at('13:05:25'),minutes1=morning+afternoon)
    assert gate['level']=='pre' and gate['confirmed_issue']=='window'
    assert gate['pre_signal']['expires_at']==at('13:05:30').isoformat()
    assert not signal.pre_signal(afternoon,at('13:05:31'))['matched']
    assert signal.pre_signal(candles('15:00'),at('15:00:58'))['matched']


async def test_afternoon_watch_reads_local_candidates_once_and_never_mutates_account(monkeypatch):
    from contextlib import asynccontextmanager
    from app.routers import minute_watch
    at_=at('13:05:10')
    queries=[]
    class DB:
        async def execute(self,sql,params):
            assert str(sql).lstrip().startswith('SELECT')
            queries.append(params)
            return self
        def mappings(self):
            return self
        def all(self):
            return [dict(code='000555',name='神州信息')]
    @asynccontextmanager
    async def connect():
        yield DB()
    from types import SimpleNamespace
    monkeypatch.setattr(minute_watch,'engine',SimpleNamespace(connect=connect))
    monkeypatch.setenv('GUANMAI_MINUTE_SOURCE','snapshot')
    async def local(codes,day,stamp):
        assert (codes,day,stamp)==(['000555'],DAY,at_)
        return {'000555':[{**native(f'13:0{i}','13:04:31',100 if i<4 else 200),'volume_basis':'native_lots'}
                          for i in range(1,5)]}
    monkeypatch.setattr(bars,'bars1_many',local)
    res=await minute_watch.watch(at_)
    assert [r['signal_level'] for r in res['items']]==['pre'] and len(queries)==1
    assert queries[0]['at']==at_ and queries[0]['strategy']==signal.STRATEGY
    assert not (await minute_watch.watch(at('12:05')))['items'] and len(queries)==1


def test_data_bucket_evidence_does_not_relax_execution_rules():
    candle, = bars.aggregate(rows(), DAY, at('09:36'))
    trace = candle['data_bucket']
    assert candle['complete'] is True
    assert len(trace['points']) == 5 and trace['span_seconds'] >= 240 and trace['complete']
    candle.update(c=candle['o'] * 1.031, h=candle['o'] * 1.04)
    gate = signal.signal([candle], at('09:36'))
    assert gate['issue'] == 'too_fast' and gate['level'] == 'none'
    assert gate['inputs'][-1]['data_bucket'] == trace
    assert gate['inputs'][-1]['evaluated_for'] == ['last_completed']


def test_native_1m_end_labels_align_to_start_minutes_in_bucket_trace():
    # Independent re-verification finding: five native 1m candles labelled
    # 09:31..09:35 (right edge) all arrived by 09:35:01. five_from_minutes maps
    # them to start slots 09:30..09:34; bucket_trace must align the calibrated
    # source convention (source_at == end label t) instead of demanding
    # source_at minute == start slot (which yielded sampled_minutes=0).
    n = [native(f'09:{m:02}', seen='09:35:01') for m in range(31, 36)]
    one = bars.one_minute_rows([], n, DAY, at('09:35:01'))
    five, = bars.five_from_minutes([], one, DAY, at('09:35:01'))
    trace = five['data_bucket']
    assert five['calibrated_minutes'] == 5
    assert trace['sampled_minutes'] == 5 and trace['complete'] is True
    assert five['complete'] is True and five['quality'] == 'ok'
    assert [p['minute'][11:16] for p in trace['points']] == ['09:30','09:31','09:32','09:33','09:34']
    # source_at / observed_at are preserved verbatim, never rewritten.
    assert [p['source_at'][11:16] for p in trace['points']] == ['09:31','09:32','09:33','09:34','09:35']
    assert all(p['observed_at'][11:19] == '09:35:01' for p in trace['points'])
    assert all(p['sampled'] for p in trace['points'])


def test_native_1m_four_of_five_is_complete_but_missing_minute_stays_listed():
    n = [native(f'09:{m:02}', seen='09:35:01') for m in (31, 32, 34, 35)]
    one = bars.one_minute_rows([], n, DAY, at('09:35:01'))
    five, = bars.five_from_minutes([], one, DAY, at('09:35:01'))
    trace = five['data_bucket']
    assert trace['sampled_minutes'] == 4 and trace['complete'] is True
    assert five['calibrated_minutes'] == 4 and five['missing_minutes'] == ['09:32']
    assert five['volume_basis'] == 'sampled_counter'   # never sum incompatible volumes
    three = bars.one_minute_rows([], n[:3], DAY, at('09:35:01'))
    gappy, = bars.five_from_minutes([], three, DAY, at('09:35:01'))
    assert gappy['data_bucket']['sampled_minutes'] == 3
    assert gappy['data_bucket']['complete'] is False and gappy['quality'] == 'gappy'


def test_repeated_native_revision_of_same_minute_counts_once():
    base = native('09:31', seen='09:31:20')
    revision = dict(base, c=10.30, observed_at=at('09:31:50').isoformat())
    others = [native(f'09:{m:02}', seen='09:35:01') for m in (32, 33, 34)]
    one = bars.one_minute_rows([], [base, revision, *others], DAY, at('09:35:01'))
    five, = bars.five_from_minutes([], one, DAY, at('09:35:01'))
    trace = five['data_bucket']
    assert trace['sampled_minutes'] == 4 and trace['complete'] is True
    assert len(trace['points']) == 4            # latest revision wins, one point per minute
    assert five['calibrated_minutes'] == 4
    # Duplicate snapshots of the same source minute never inflate the count.
    snap = rows()
    dup = [dict(snap[1]), dict(snap[1], observed_at=at('09:30:40').isoformat()),
           *snap[2:4]]                          # only 09:30(x2),09:31,09:32 -> 3 minutes
    candle, = bars.aggregate(dup, DAY, at('09:35'))
    assert candle['data_bucket']['sampled_minutes'] == 3
    assert candle['data_bucket']['complete'] is False


def test_late_native_1m_is_invisible_before_receipt_and_counts_after():
    n = [native(f'09:{m:02}', seen='09:35:01') for m in range(31, 35)]
    late = native('09:35', seen='09:36:10')      # right-edge 09:35 arrives late
    early = bars.one_minute_rows([], [*n, late], DAY, at('09:35:30'))
    five_early, = bars.five_from_minutes([], early, DAY, at('09:35:30'))
    assert five_early['calibrated_minutes'] == 4
    assert five_early['data_bucket']['sampled_minutes'] == 4
    assert five_early['missing_minutes'] == ['09:34']
    assert all(quote_time(p['observed_at']) <= at('09:35:30')
               for p in five_early['data_bucket']['points'] if p['observed_at'])
    after = bars.one_minute_rows([], [*n, late], DAY, at('09:36:11'))
    five_after, = bars.five_from_minutes([], after, DAY, at('09:36:11'))
    assert five_after['calibrated_minutes'] == 5
    assert five_after['data_bucket']['sampled_minutes'] == 5
    assert five_after['data_bucket']['complete'] is True


def test_mixed_snapshot_and_native_minutes_align_separately():
    # Snapshot rows keep the start convention; native 1m keeps the end convention.
    snap = rows()[:3]                            # 09:25 baseline + 09:30,09:31 snapshots
    n = [native(f'09:{m:02}', seen='09:35:01') for m in (33, 34, 35)]
    one = bars.one_minute_rows(snap, n, DAY, at('09:35:01'))
    five, = bars.five_from_minutes(bars.aggregate(snap, DAY, at('09:35:01')), one, DAY, at('09:35:01'))
    trace = five['data_bucket']
    assert trace['sampled_minutes'] == 5 and trace['complete'] is True
    assert five['calibrated_minutes'] == 3 and five['missing_minutes'] == []
    kinds = {p['minute'][11:16]: p['sampled'] for p in trace['points']}
    assert kinds == {'09:30': True, '09:31': True, '09:32': True, '09:33': True, '09:34': True}
