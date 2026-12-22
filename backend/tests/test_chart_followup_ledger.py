from datetime import date
from app.services.history_catalog import chart_cutoff,valid_bars
from app.services.execution_ledger import summarize

def test_latest_chart_does_not_change_default_signal_boundary():
 assert chart_cutoff('2026-11-11','latest',date(2026,11,16))=='2026-11-17'
 assert chart_cutoff('2026-11-11','signal',date(2026,11,16))=='2026-11-11'
 bars=[dict(t=d,o=10,c=10,h=11,l=9) for d in ['2026-11-10','2026-11-13','2026-11-17']]
 assert len(valid_bars(bars,'2026-11-17'))==2
 assert len(valid_bars(bars,'2026-11-11'))==1

def test_reconstructed_profit_cannot_be_counted_as_live_entry():
 s=dict(id=1,trade_date='2026-11-11',code='000001',name='测试',strategy='test',result={'execution_origin':'eod_reconstruction','paths':[dict(hold=1,status='evaluated',net_pct=9)]})
 r=summarize([s],[])
 assert r['entry_confirmed']==0 and not r['items'][0]['paths'] and r['items'][0]['reconstructed_paths']
 e=dict(signal_id=1,kind='entry',created_at='2026-11-11',payload={'state':'simulated'})
 r=summarize([s],[e]);assert r['entry_confirmed']==1 and r['mature_common']==0
