from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
from reconcile_audit_samples import correct, reconcile
from app.services import audit_samples


def test_audit_counts_verified_empty_auction_and_preserves_provenance(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_AUDIT_SAMPLE_ROOT',str(tmp_path))
    api='auction_one_word_limit'
    body={'todayList':[], 'dtCount':0, 'zt1Count':0, 'zt2Count':0}
    day='2026-12-11'
    stamp=day+'T09:29:00+08:00'
    params={'tradeDate':day}
    assert audit_samples.save(api,params,body,{'status':'empty'},day,stamp)
    assert audit_samples.read(api,params,day)['total_rows']==0
    assert not audit_samples.read(api,params,'2026-12-10')
    assert not audit_samples.published_zero(api,params,{**body,'dtCount':1},stamp)
    assert not audit_samples.published_zero(api,params,body,day+'T09:10:00+08:00')
    row={'api':api, 'status':'ready', 'rows_or_keys':1,'params':params,'local_sample':{'received_at':stamp}}
    result=reconcile({'items':[row],'total':1,'completed':1,'running':False},tmp_path)
    assert result['counts']=={'empty':1} and row['verified_zero']
    assert not correct({**row,'local_sample':{'received_at':day+'T09:30:00+08:00'}},tmp_path)


def test_truncated_retained_financial_observations_preserve_scope():
    row={'api':'finance_cashflow','rows':[{'plrq':'20261001','jzrq':'20260630'}],'truncated':True}
    fixed=audit_samples.reconcile_sample(row)
    assert fixed.get('first_date') is None and fixed['retained_date_range']['first']=='2026-10-01'
    assert fixed['source_date_basis']=='披露日'

def test_partial_nested_auction_examples_only_prove_a_minimum():
    data={'api':'auction_one_word_limit','params':{'tradeDate':'2026-12-10'},
          'rows':[{'todayList':[{'code':str(600000+i)} for i in range(20)]}],'total_rows':1}
    fixed=audit_samples.reconcile_sample(data)
    assert fixed['reported_count']==20 and fixed['count_kind']=='retained_minimum'

def test_no_http_is_transport_not_business_rejection(tmp_path):
    row={'api':'holding_fund','status':'error','code':'network_error','http_status':None,'failure_class':'business_code'}
    report=reconcile({'running':False,'completed':1,'total':1,'items':[row]},tmp_path)
    assert report['items'][0]['failure_class']=='transport_error'
    assert report['counts']=={'error':1}

def test_gateway_success_with_inner_404_cannot_be_a_tick():
    from app.services.interface_audit import inspect_response,response_evidence
    api='market_tick_history'; day='2026-12-11'; payload={'error':'404:资源不存在，请检查日期与股票代码是否正确'}
    result=inspect_response(api,{'data':payload,'ok':True,'code':0},day)
    assert (result['status'],result['rows_or_keys'],result['failure_class'])==('empty',0,'source_resource_missing')
    assert response_evidence(api,payload)[2]==[]
    missing=audit_samples.reconcile_sample({'api':api,'rows':[payload],'raw_preview':payload,'total_rows':1})
    assert missing['total_rows']==0 and missing['eligible_day'] is None
    assert inspect_response(api,{'data':{'error':'bad source'},'ok':True},day)['status']=='error'

def test_old_shape_checked_query_does_not_return_a_provider_error_as_a_stock_trade():
    from app.services.data_browser import cached_display
    result=cached_display({'api':'market_tick_history','status':'ready','shape_checked':True,
                           'rows':[{'error':'404:资源不存在'}],'total_rows':1})
    assert result['receipt_state']=='source_resource_missing' and result['rows']==[] and result['status']=='empty'

def test_slow_disclosed_history_uses_one_bounded_probe():
    from audit_all_endpoints import probe_timeout
    assert probe_timeout('northbound_hk_history_sh',15)==45
    assert probe_timeout('holding_institution_summary',60)==60
    assert probe_timeout('market_tick_history',15)==15
