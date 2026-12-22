from datetime import datetime
from app.services.interface_audit import inspect_response,merge_quotes,enrich_report
from app.services.data_evidence import SH

def test_lhb_nested_dates_not_misreported_as_missing():
    r=inspect_response('lhb_daily',{'ok':True,'data':{'reason':[{'thsCode':'000001','endDate':'2026-09-16'}]}},'2026-09-16')
    assert r['rows_or_keys']==1 and r['date_check']=='contains_requested'
    assert inspect_response('lhb_daily',{'ok':True,'data':{'reason':[{'thsCode':'000001','endDate':'2026-09-11'}]}},'2026-09-16')['date_check']=='other_dates'

def test_live_timestamp_is_source_not_fetch_time():
    r=inspect_response('market_quote',{'ok':True,'data':{'p':10,'t':'2026-09-17 11:31:00'},'_meta':{'fetchedAt':'2026-09-17 14:00:00'}},'2026-09-17',datetime(2026,9,17,14,0,tzinfo=SH))
    assert r['quote_states']=={'stale':1}

def test_targeted_quote_never_blends_old_volume_ratio_or_wrong_date():
    old=[{'dm':'000001','p':10,'lb':2,'t':'2026-09-17 10:00:00'}]
    new=[{'dm':'000001','p':11,'t':'2026-09-17 10:01:00'}]
    merged=merge_quotes(old,new,'2026-09-17')
    assert merged[0]['p']==11 and 'lb' not in merged[0]
    assert merge_quotes(old,[dict(new[0],t='2026-09-16 15:00:00')],'2026-09-17')[0]['p']==10

def test_smoke_categories_keep_empty_and_error_distinct():
    report=enrich_report({'items':[{'api':'a','status':'empty'},{'api':'b','status':'error'}]}, {'endpoints':{'a':{'category':'竞价'},'b':{'category':'竞价'}}})
    assert report['categories']['竞价']=={'total':2,'ready':0,'empty':1,'error':1,'untested':0}


def test_component_directory_counts_members_and_allows_legitimate_zero_metrics():
    from app.services.interface_audit import response_evidence as evidence
    assert evidence('sector_detail_list',{'sector_name':'交通','count':0,'stocks':[]})[0]==0
    stocks=[{'dm':'000001.SZ','mc':'公司'}, {'dm':'000002.SZ','mc':'公司2'}]
    assert evidence('sector_detail_list',{'sector_name':'交通','stocks':stocks})==(2,'records',stocks)
    assert evidence('northbound_north_history',{'bxall':0,'hgtall':0,'sgtall':0})[0]==1
    assert evidence('x',{'metadata':{'name':'header'},'page':2,'items':[{},None,[]]})[0]==0


def test_five_levels_are_one_quote_and_empty_book_or_factor_envelope_is_empty():
    from app.services.interface_audit import response_evidence as evidence
    book={'t':'2026-12-09 10:00:00','pb':[],'ps':[],'vs':[],'vb':[]}
    assert evidence('market_five',book)[0]==0
    assert evidence('market_five',{**book,'pb':[0,0,0,0,0]})[0]==1
    context={'code':'600198','trade_date':'20261208','factors':{'pe_ttm':None,'rsi_14':22}}
    assert evidence('factors_valuation',context)[0]==0
    assert evidence('factors_valuation',{**context,'factors':{'pe_ttm':0}})[0]==1
    assert evidence('x',{'token':'sensitive','count':3,'data':[]})[0]==0


def test_tabular_envelopes_and_calendar_dates_report_only_observable_records():
    from app.services.interface_audit import response_evidence as evidence
    data={'colNameList':['date1','dmqx'],'contentList':[['20261208',0],['20261207',None],[],{}]}
    assert evidence('anomaly_emotion_cycle',data)==(1,'records',[{'date1':'20261208','dmqx':0}])
    info=inspect_response('basic_trade_calendar',{'ok':True,'data':['20261207','20261208']},'2026-12-08')
    assert info['rows_or_keys']==2 and info['date_check']=='contains_requested'

def test_quote_code_and_time_alone_are_not_a_market_observation():
    from app.services.interface_audit import response_evidence as evidence
    assert evidence('market_quote_multi',[{'dm':'600198','t':'2026-12-09 09:30:00'}])[0]==0
    assert evidence('market_quote_multi',{'600198':{}})[0]==0
    assert evidence('market_quote_multi',[{'dm':'600198','pc':0}])[0]==1
