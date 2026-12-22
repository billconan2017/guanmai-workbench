"""Offline controls for the one-day opening trial. Nothing touches a real account."""
import copy
from pathlib import Path
import sys
import json

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts import youzi_ab as trial, youzi_ab_execution as ex

DAY='2026-12-21'
AT=ex.quote_time(DAY+' 09:51:00')
CODE='600001'


def inputs():
    state=ex.paper.initial(ex.quote_time(DAY+' 09:00:00'))
    state['rules'].update(version=ex.dynamic_entry.VERSION,effective_at=state['started_at'])
    candidate=dict(id=701,code=CODE,name='示例',strategy=ex.dynamic_entry.STRATEGY,trade_date=DAY,
                   created_at=ex.quote_time(DAY+' 09:30:00'),
                   evidence=dict(previous_date='2026-12-18',source_frozen_at='2026-12-18T17:20:00+08:00',
                                 opening_eligible=False))
    bars=[dict(t=DAY+' '+t+':00',o=o,c=c,h=max(o,c)+.02,l=min(o,c)-.02,v=v,sf=0)
          for t,o,c,v in [('09:35',10.1,10.2,100),('09:40',10.2,10.3,100),('09:45',10.3,10.2,100),('09:50',10.2,10.35,150)]]
    pkt={CODE:dict(minutes=bars,minutes_observed_at=AT.isoformat(),sector=dict(allowed=True),
              quote=dict(t=AT.isoformat(),p=10.36,yc=10,pc=3.6,v=100,h=10.4,l=10),
              limits=[dict(t=DAY,h=11,l=9)])}
    return state,candidate,pkt


def test_separate_books_different_gate_real_dynamic_and_no_ledger_writes():
    book,c,pk=inputs()
    untouched=copy.deepcopy(book)
    q=[dict(dm=f'{i:06}',p=10,pc=1,v=2,t=AT.isoformat()) for i in range(1100)]
    full=ex.paper.market_gate({ex.YZ:dict(payload=q)},AT)
    bare=ex.paper.market_gate({},AT)
    states=ex.PaperTrial(book).states
    report=ex.simulate(states,AT,[DAY],[c],pk,pk,(full,bare))
    assert len(report['normal']['actions'])==1
    for arm in ('no_youzi','strict'):
        assert not report[arm]['actions'] and report[arm]['blocked'][0]['stage']=='market'
    assert book==untouched and not states['strict']['positions']
    assert all(term not in json.dumps(report) for term in ('cash','shares','cost','equity'))
    # The same input twice cannot create a second order.
    assert not ex.simulate(states,AT,[DAY],[c],pk,pk,(full,bare))['normal']['actions']


def test_only_strict_sale_lacks_tencent_bands():
    book,c,pk=inputs()
    market=dict(allowed=True)
    held,_=ex.paper.advance(book,AT,[DAY],[c],pk,market)
    states=ex.PaperTrial(held).states
    next_day='2026-12-22'
    tick=ex.quote_time(next_day+' 09:35:00')
    pk[CODE].update(quote=dict(t=tick.isoformat(),p=9.6,h=10,l=9.5,v=55),
                    limits=[dict(t=next_day,h=11,l=9,source='tencent_quote_crosschecked')])
    clean={CODE:{**pk[CODE],'limits':[]}}
    out=ex.simulate(states,tick,[DAY,next_day],[],pk,clean,(market,market))
    assert out['normal']['actions']==out['no_youzi']['actions']
    assert out['normal']['actions'][0]['side']=='sell'
    assert not out['strict']['actions'] and out['strict']['blocked'][0]['stage']=='exit'


def test_no_other_public_reuse_or_future():
    assert not ex.allowed_band(dict(source='local_limit_receipt',original_source='tencent_quote_crosschecked',t=DAY),DAY,AT,True)
    assert not ex.allowed_band(dict(t=DAY,source='local_daily_file',observed_at=DAY+' 09:59:00'),DAY,AT,False)
    assert ex.allowed_band(dict(t=DAY,source='basic_stock_instrument'),DAY,AT,True)
    assert not ex.safe_source({'source':'sina'})
    assert not ex.safe_source({'src':'youzi'})


def test_match_requires_actual_evidence_not_a_later_gate(monkeypatch):
    rows=[dict(code=CODE,p=10,pc=1,v=2,t=AT.isoformat())]
    monkeypatch.setattr(ex,'_exact',lambda *a:dict(payload=rows))
    audit=dict(at=AT,market=dict(youzi_sample=0,allowed=True,sample=5000),decisions=[])
    info,pair=ex.gate_pair(None,DAY,audit)
    assert pair is None and info['status']=='baseline_mismatch'
    monkeypatch.setattr(ex,'_exact',lambda *a:dict(payload=[dict(rows[0],src='youzi')]))
    assert ex.gate_pair(None,DAY,audit)[0]['status']=='unverified_source'
    assert trial.seed(None,DAY,AT)==(None,'late_start')


def test_no_samples_does_not_claim_zero_trades():
    stats=trial.summarize([])
    assert stats['normal'] is stats['without_youzi'] is None
    assert stats['actions']['strict'] is None
    assert stats['actual_latest'] is None


def test_live_schedule_covers_final_opening_sample_without_lunch_or_next_day():
    stamps=[t.strftime('%H:%M') for t in trial.slots(DAY)]
    assert stamps[0]=='09:14' and stamps[-1]=='15:40' and len(stamps)==len(set(stamps))
    assert {'09:25','09:26','09:45','09:46','10:01','11:31','15:01'}.issubset(stamps)
    assert not any('11:31'<s<'13:00' for s in stamps)
