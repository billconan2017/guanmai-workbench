from app.services.entry_quality import features,accepts

def test_old_gate_rejects_negative_body_and_future_bars_do_not_change_features():
    bar={'t':'2026-09-23 09:35:00','o':7.75,'c':7.74,'h':7.98,'l':7.69,'v':100,'sf':0}
    f=features('2026-09-23',[bar],4.03)
    assert f['gate']=='rejected' and not accepts(f,'baseline')
    assert f==features('2026-09-23',[bar,dict(bar,t='2026-09-23 09:45:00',c=7.97)],4.03)

def test_filters_are_independent_and_missing_not_a_pass():
    f={'gate':'confirmed','body_pct':5.1,'close_location':.96,'auction_pct':4.5}
    assert accepts(f,'baseline') and accepts(f,'close70') and accepts(f,'auction5')
    assert not accepts(f,'surge3')
    assert not accepts({'gate':'unknown'},'baseline')
    assert not accepts(dict(f,auction_pct=None),'auction5')

def test_filter_report_counts_lost_winners_not_only_avoided_losses():
    import importlib.util
    from pathlib import Path
    path=Path(__file__).resolve().parents[2]/'scripts/audit_entry_filters.py'
    spec=importlib.util.spec_from_file_location('entry_audit',path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    rows=[{'features':{'gate':'confirmed','body_pct':body},'paths':[{'hold':1,'status':'reference','net_pct':net}]} for body,net in [(5,6),(4,4),(5,-2),(2,3)]]
    result=m.compare(rows,'surge3',1)
    assert result['removed_winners']==2 and result['removed_losers']==1
    assert result['evaluated']==1 and result['mean_net_pct']==3
