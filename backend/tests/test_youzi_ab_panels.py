"""No production data, no network. A non-observation isn't a strategy decision."""
from datetime import datetime
from pathlib import Path
import json
import pytest


@pytest.fixture
def panel(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from scripts import youzi_ab_panels as p
    return p


DAY='2026-12-21'
PREV='2026-12-18'


def clock(p,hm,day=DAY):
    return datetime.fromisoformat(f'{day}T{hm}:00').replace(tzinfo=p.SH)


class Reads:
    def __init__(self,*results):
        self.queue=list(results)

    def execute(self,sql,args):
        assert sql.lstrip().startswith('SELECT')
        self.row=self.queue.pop(0)

    def fetchall(self):
        return self.row

    def fetchone(self):
        return self.row


def test_future_or_naive_sample_is_not_allowed(panel):
    with pytest.raises(ValueError):
        panel.sample(None,PREV,clock(panel,'09:30'))
    with pytest.raises(ValueError):
        panel.sample(None,DAY,datetime(2026,12,21,9,30))


def test_bid_pool_last_round_counts_only_fresh_and_priced(panel):
    c=['600000','600001','600002']
    at=clock(panel,'09:20')
    metrics={k:dict(quote_at=f'{DAY}T{t}',price_valid=True)
             for k,t in zip(c,['09:19:30','09:19:29','09:20:01'])}
    out=panel._poll(Reads([(1,at,metrics,False,True)]),DAY,at,c)
    assert out['rounds']==1 and out['last']['fresh_priced']==1 and out['full_rounds']==0


def _replay(panel,extra=None,mismatch=False,unknown=False):
    seen=clock(panel,'09:26')
    key=panel.auction_evidence.RANKINGS[0]
    row=dict(code='600000',name='测试',qczf=4,qccje=100000000,qcwtje=120000000,
             time=DAY,period=0)
    row.update(extra or {})
    merged=panel.auction_evidence.merge_rankings({key:dict(ok=True,data=[row])},DAY)['data']
    prior=dict(hot_codes=['600000'],rows=[{'code':'600000'}],rule=panel.VERSION,
               sources=[dict(api=api,fetched_at=clock(panel,'17:10',PREV)) for api in panel.CLOSE_APIS])
    if unknown:
        prior['sources'][0]['api']='youzi_auction_snapshot'
    signals=[dict(strategy=k,auction_fetched_at=seen.isoformat(),row=dict(code='600000'))
             for k in (panel.STRATEGY,'hot_auction_v1')]
    rt=Reads((seen,dict(previous_date=PREV,signals=signals)),(clock(panel,'17:32',PREV),prior),
             (seen,[] if mismatch else merged),[('auction_rank:'+key,'ready',[row])],
             [('600000',seen.replace(second=0,microsecond=0))])
    return panel._selection(rt,DAY,clock(panel,'09:45'))


def test_frozen_pick_replays_from_named_receipts_only(panel):
    out=_replay(panel)
    assert out['equal'] and out['without_youzi'][panel.STRATEGY]==['600000']
    assert _replay(panel,mismatch=True)['equal'] is None
    assert _replay(panel,unknown=True)['equal'] is None
    for fields in [dict(src='sina'),dict(source='youzi'),dict(time=DAY+' 09:27:00')]:
        assert _replay(panel,extra=fields)['without_youzi'] is None


def test_separate_candidate_pool_and_late_benchmark(panel, monkeypatch):
    entry=dict(day=DAY,source='fuyao',day_basis='session_final',pool='auction_poll',
               auction_phase='closed',data_status='final',
               provider_at=clock(panel,'09:25'),received_at=clock(panel,'09:26'),
               items=[dict(code='600001',auction_price=10),dict(code='600002',auction_price=9)])
    monkeypatch.setattr(panel.fuyao_panels,'read',lambda *args: entry)
    out=panel._ths(DAY,clock(panel,'09:27'),'auction',['600001'])
    assert out['sample_prices']=={'600001':10}
    assert not panel._ths(DAY,clock(panel,'09:25'),'benchmark',[])
    entry['pool']='explicit'
    assert not panel._ths(DAY,clock(panel,'09:27'),'auction',['600001'])


def test_liangmai_measured_source_time_required(panel):
    now=clock(panel,'09:45')
    raw=[dict(dm=f'60000{i}',mc='测试',zljlr=20,t=t) for i,t in enumerate((
        DAY+'09:44:00',DAY+'09:32:00',DAY+'09:46:00',PREV+'09:44:00',DAY+'09:43:00'))]
    raw[-1]['source']='youzi'
    result=panel._flow_coverage('flow_main_inflow_rate_rank',raw,now,DAY,now,['600000','600001'])
    assert result['dated']==2 and result['fresh_candidate_codes']==['600000']
    assert result['within_300s']==1


def test_no_eod_or_future_attempt_in_opening_report(panel, monkeypatch, tmp_path):
    root=tmp_path/DAY/'intraday'
    monkeypatch.setenv('GUANMAI_SNAPSHOT_ROOT',str(tmp_path))
    for t,slot in [('09:31','0931'),('09:45','0945')]:
        path=root/slot/'capital-flow-attempt.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(finished_at=clock(panel,t).isoformat(),
                                      errors=dict(flow_sector_map='最新日期为前一天'))))
    result=panel._liangmai_flow(DAY,clock(panel,'09:44'),[])
    assert result['eod'] is None and result['intraday'] is None
    assert result['latest_attempt']==dict(finished=clock(panel,'09:31').isoformat(),
                                          errors=dict(flow_sector_map='wrong_date'))


def test_unobserved_funds_are_not_zeros(panel):
    seen=clock(panel,'09:42')
    series={'600001':[dict(t=DAY+' 09:41',date=DAY,main=0)],
            '600002':[dict(t=DAY+' 09:43',date=DAY,main=133)]}
    flow=panel._youzi_flow(Reads((seen,dict(source_date=DAY,series=series)),None,None,None),
                           DAY,clock(panel,'09:45'),['600001','600002'])
    assert set(flow)=={'1min'} and flow['1min']['dated']==1
    assert flow['1min']['candidate_coverage']==1 and flow['1min']['within_120s']==0
