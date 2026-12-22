"""Offline checks for a fourth account with only the market gate changed."""
import copy
from datetime import timedelta
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts import rolling_evidence, youzi_ab as trial, youzi_ab_execution as ex

DAY='2026-12-21'
AT=ex.quote_time(DAY+' 09:51:00')


def quotes(n,up,*,start=0,age=5):
    return [dict(code=f'{i+start:06}',p=10.1 if i<up else 9.9,pc=1 if i<up else -1,
                 yc=10,v=123,t=(AT-timedelta(seconds=age)).isoformat()) for i in range(n)]


def setup_round(monkeypatch,lm,yz):
    packets={api:dict(payload=rows,status='ready',fetched_at=AT) for api,rows in [(ex.LM,lm),(ex.YZ,yz)]}
    monkeypatch.setattr(ex,'_exact',lambda cur,day,api,stamp,at: packets[api])
    return dict(id=1,at=AT,market=ex.paper.market_gate(packets,AT),buys=0,sells=0,
                decisions=[dict(code='600001',entry_stage='market',state='blocked')])


def sample(rows,stamp=AT):
    return rows,dict(status='ok',batches=1,latest_at=stamp.isoformat())


def test_real_tape_rehearsal_never_uses_a_later_receipt_or_zero_volume(monkeypatch,tmp_path):
    monkeypatch.setenv('GUANMAI_ROLLING_ROOT',str(tmp_path))
    tape=rolling_evidence.Tape(DAY)
    rows=quotes(6,6,start=999)
    rows[1]['v']=0
    rows[2]['t']=(AT-timedelta(seconds=21)).isoformat()
    rows[3]['t']=(AT+timedelta(seconds=1)).isoformat()
    try:
        for i,part in enumerate((rows[:4],rows[4:])):
            batch=tape.begin(i,AT-timedelta(seconds=2),[q['code'] for q in part])
            tape.finish(batch,AT,part,part,'ok',lambda:AT+timedelta(seconds=i))
    finally:
        tape.close()
    audit=setup_round(monkeypatch,quotes(999,349),[])
    result=ex.PaperTrial(None).run(None,DAY,audit,[])
    gate=result['gate']
    assert 'simulation' not in result
    assert gate['normal']['sample']==999 and gate['without_youzi']['data_issue']
    assert gate['rolling_evidence']['sample_rows']==1
    assert gate[ex.ROLLING]['sample']==1000 and gate[ex.ROLLING]['allowed']
    summary=trial.summarize([result])
    assert summary['normal_rolling']['recovered']==summary[ex.ROLLING]['recovered']==1
    assert summary[ex.ROLLING]['recovered_at_least_5000']==0
    assert summary[ex.ROLLING]['recovered_direction_changes']==summary[ex.ROLLING]['recovered_affected_candidates']==1
    assert summary[ex.ROLLING]['affected_candidates']==1 and not summary['rolling_missing_rounds']


def test_newer_source_wins_ties_prefer_native_and_neither_changes_the_baseline(monkeypatch):
    audit=setup_round(monkeypatch,quotes(999,349),quotes(5000,0))
    extra=quotes(4,4,start=996)
    extra[0]['t']=(AT-timedelta(seconds=10)).isoformat()
    extra[1]['t']=AT.isoformat()
    extra[-1].update(pc=-1,p=9.9)
    monkeypatch.setattr(ex,'read_sample',lambda at:sample(extra))
    result=ex.PaperTrial(None).run(None,DAY,audit,[])
    g=result['gate']
    assert g['normal']==g['normal_rolling'] and g['normal']['sample']==5000
    assert g[ex.ROLLING]['sample']==1000 and g[ex.ROLLING]['breadth_pct']==35
    assert g['rolling_evidence']['added']==1 and g[ex.ROLLING]['youzi_sample']==0
    s=trial.summarize([result,result])
    assert s['normal']['at_least_5000']==2 and s['without_youzi']['insufficient']==2
    assert s[ex.ROLLING]['direction_changes']==s[ex.ROLLING]['changes_with_both_covered']==2
    assert s[ex.ROLLING]['affected_rounds']==s[ex.ROLLING]['affected_candidate_checks']==2
    assert s[ex.ROLLING]['affected_candidates']==1


def test_never_replace_healthy_native_or_read_on_baseline_mismatch(monkeypatch):
    audit=setup_round(monkeypatch,quotes(1000,349),[])
    seen=[]
    def read(at):
        seen.append(at)
        return sample(quotes(5000,5000,age=0))
    monkeypatch.setattr(ex,'read_sample',read)
    experiment=ex.PaperTrial(None)
    g=experiment.run(None,DAY,audit,[])['gate']
    assert g[ex.ROLLING]==g['without_youzi'] and not g['rolling_evidence']['used']
    audit['market']['sample']=5000
    assert experiment.run(None,DAY,audit,[])['gate']['status']=='baseline_mismatch'
    assert seen==[AT]


def test_no_snapshot_invention_for_missing_legacy_data_or_empty_batches(monkeypatch):
    audit=setup_round(monkeypatch,[],[])
    monkeypatch.setattr(ex,'read_sample',lambda at:sample([]))
    fresh=ex.PaperTrial(None).run(None,DAY,audit,[])
    old=copy.deepcopy(fresh)
    for key in (ex.ROLLING,'normal_rolling','rolling_evidence'):
        del old['gate'][key]
    s=trial.summarize([fresh,old])
    assert s['rolling_empty_rounds']==1 and s['rolling_missing_rounds']==1
    assert s[ex.ROLLING]['insufficient']==2 and s[ex.ROLLING]['recovered']==0


@pytest.mark.parametrize('condition',['missing','failure','future','wrong_source'])
def test_missing_or_bad_receipts_do_not_destroy_paired_arms(monkeypatch,condition):
    audit=setup_round(monkeypatch,[],quotes(1050,500))
    def read(at):
        if condition=='missing':
            return [],dict(status='missing',batches=0,latest_at=None)
        if condition=='failure':
            raise OSError('must not publish raw exceptions')
        if condition=='future':
            return sample(quotes(1000,500),AT+timedelta(seconds=1))
        return sample([dict(q,src='youzi') for q in quotes(1000,500)])
    monkeypatch.setattr(ex,'read_sample',read)
    result=ex.PaperTrial(None).run(None,DAY,audit,[])
    assert 'must not publish' not in json.dumps(result)
    assert result['gate'][ex.ROLLING]==result['gate']['without_youzi']
    s=trial.summarize([result])
    assert s['rolling_missing_when_needed']==s['rolling_missing_rounds']==1
    assert s['rolling_errors']==int(condition!='missing')
    assert s[ex.ROLLING]['insufficient']==1 and s[ex.ROLLING]['recovered']==0


def test_recovered_breadth_only_affects_fourth_book_and_never_supplies_order_quotes(monkeypatch,tmp_path):
    audit=setup_round(monkeypatch,[],[])
    monkeypatch.setattr(ex,'read_sample',lambda at:sample(quotes(1100,600)))
    monkeypatch.setattr(ex,'signals',lambda *args:[])
    def packets(cur,day,audit,candidates,held,quotes,calendar):
        assert not quotes
        return {},{}
    monkeypatch.setattr(ex,'packets',packets)
    def advance(book,at,calendar,candidates,inputs,gate):
        assert inputs=={}
        state=copy.deepcopy(book)
        if gate['allowed']:
            state['orders'].append(dict(side='buy',code='600001'))
        return state,dict(confirmed=0,stale_codes=[],decisions=[])
    monkeypatch.setattr(ex.paper,'advance',advance)
    seed=dict(orders=[],positions=[])
    exp=ex.PaperTrial(seed)
    result=exp.run(None,DAY,audit,[DAY])
    assert seed['orders']==[]
    assert [k for k in exp.states if exp.states[k]['orders']]==[ex.ROLLING]
    trial.publish(tmp_path/'rounds/01.json',result)
    trial.publish(tmp_path/'frames/01.json',dict(at=AT.isoformat(),mode='live_read_only',seed='stub'))
    trial.write_summary(tmp_path)
    s=json.loads((tmp_path/'summary.json').read_text())['execution']
    assert s['actions'][ex.ROLLING]['buys']==1 and s['actions']['no_youzi']['buys']==0
    assert s['decisions_changed'][0][ex.ROLLING]==result['simulation'][ex.ROLLING]['actions']
    assert '去柚子 + 量脉分批' in (tmp_path/'对照报告.md').read_text()
