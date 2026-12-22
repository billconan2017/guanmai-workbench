import json
import pytest
import asyncio
from app.services import data_browser as b

def test_auth_fields_cannot_be_overridden():
    for api,params in [('unknown',{}),('factors_valuation',{'ts_code':'600519','token':'x'})]:
        try:asyncio.run(b.query(api,params))
        except ValueError:pass
        else:raise AssertionError('unexpected acceptance')

def test_persistent_cache_is_parameter_isolated(tmp_path,monkeypatch):
    monkeypatch.setattr(b,'ROOT',tmp_path)
    k=b.key_for('factors_valuation',{'ts_code':'600519'})
    b.store(k,{'status':'ready','rows':[{'pe_ttm':None}]})
    assert b.store(k)['rows'][0]['pe_ttm'] is None
    assert b.store(b.key_for('factors_valuation',{'ts_code':'000001'})) is None
    assert (tmp_path/'data_queries.sqlite3').stat().st_mode & 0o777 == 0o600

def test_clean_and_nested_data(monkeypatch):
    monkeypatch.setattr(b.liangmai.settings,'liangmai_token','secret-test-token')
    assert b.clean({'token':'x','data':[{'v':'secret-test-token','price':None}]})=={'data':[{'v':'[REDACTED]','price':None}]}
    assert b.table_data({'group':[{'x':1}]})==[{'group':[{'x':1}]}]

def test_cache_read_never_calls_provider(tmp_path,monkeypatch):
    monkeypatch.setattr(b,'ROOT',tmp_path)
    async def fail(*args,**kwargs):raise AssertionError('provider called')
    monkeypatch.setattr(b.liangmai,'call',fail)
    assert asyncio.run(b.query('factors_valuation',{'ts_code':'600519'}))['status']=='untested'

def test_failure_does_not_surface_stale_success(tmp_path,monkeypatch):
    monkeypatch.setattr(b,'ROOT',tmp_path)
    async def error(*args,**kwargs):return {'ok':False,'code':'403','data':None,'msg':'权限不足','_meta':{}}
    monkeypatch.setattr(b.liangmai,'call',error)
    result=asyncio.run(b.query('factors_valuation',{'ts_code':'600519'},True))
    assert result['status']=='error' and result['rows']==[]
    assert asyncio.run(b.query('factors_valuation',{'ts_code':'600519'}))['status']=='error'

def test_valuation_flattens_only_documented_fields_and_flags_missing():
    rows,warnings=b.factor_rows('factors_valuation',{'code':'600519','trade_date':'20260918','factors':{'pe_ttm':7.2,'pb':6.2,'rsi_14':33}})
    assert rows[0]['pe_ttm']==7.2 and rows[0]['pe_ttm_rank'] is None
    assert 'rsi_14' not in rows[0]
    assert any('计算完成时间' in w for w in warnings)
    assert any('pe_ttm_rank' in w for w in warnings)

def test_relevance_is_not_connection_status():
    from app.services.data_purpose import purpose,availability
    assert purpose('stockpool_limit_up',b.CATALOG['stockpool_limit_up'])['tier']=='短线核心'
    assert '待复测' in availability({'status':'error'})
    assert purpose('factors_valuation',b.CATALOG['factors_valuation'])['tier']=='个股研究'
    assert purpose('fund_kline_history',b.CATALOG['fund_kline_history'])['tier']=='非A股常用'
    assert purpose('indicator_ma_legacy',b.CATALOG['indicator_ma_legacy'])['tier']=='备用重复'

def test_factor_fallback_records_actual_source(tmp_path,monkeypatch):
    monkeypatch.setattr(b,'ROOT',tmp_path)
    async def call(api,*args,**kwargs):
        if api=='factors_valuation':return {'ok':False,'code':'deadline_exceeded','data':None,'_meta':{}}
        return {'ok':True,'code':0,'data':{'code':'600519','trade_date':'20260918','factors':{'pe_ttm':7}},'_meta':{}}
    monkeypatch.setattr(b.liangmai,'call',call)
    r=asyncio.run(b.query('factors_valuation',{'ts_code':'600519'},True))
    assert r['status']=='local' and r['source_api']=='factors_all'
    assert r['requested_error']=='deadline_exceeded' and r['rows'][0]['pe_ttm']==7

def test_catalog_removes_empty_failed_and_untested_but_can_restore_recovered_api():
    statuses=['ready','empty','error',None]
    full={'items':[{'api':str(i),'audit':dict(status=s,rows_or_keys=4 if s=='ready' else 0,tested_at='2026-11-13T10:00:00+08:00')} for i,s in enumerate(statuses)]}
    assert [x['api'] for x in b.visible_catalog(full,{})['items']]==['0']
    disabled=b.visible_catalog(full,{})['disabled']
    assert len(disabled)==1 and disabled[0]['api']=='2' and disabled[0]['status']=='disabled' and disabled[0]['reason']
    observed={'0':dict(status='empty',rows_or_keys=0,tested_at='2026-11-16T10:00:00+08:00'), '2':dict(status='ready',rows_or_keys=20,tested_at='2026-11-16T10:00:00+08:00')}
    filtered=b.visible_catalog(full,observed)
    assert [x['api'] for x in filtered['items']]==['2'] and filtered['hidden']==3 and not filtered['disabled']

def test_stock_dragon_query_matches_both_symbol_and_day_without_filtering_other_cache_keys(tmp_path,monkeypatch):
    from app.chart_feed import market_snapshots
    from app.services import research_receipts
    async def no_business_receipts(*args):return []
    monkeypatch.setattr(research_receipts,'history',no_business_receipts)
    monkeypatch.setattr(market_snapshots,'archive_store',market_snapshots.SnapshotStore(tmp_path/'warehouse'))
    monkeypatch.setattr(b,'ROOT',tmp_path)
    async def sample(api,params,**kwargs):
        assert api=='lhb_daily' and params=={'date':'2026-12-08'}
        return {'ok':True,'code':0,'data':{'reason':[{'thsCode':'600198.SH','endDate':'2026-12-08'},
            {'thsCode':'600198.SH','endDate':'2026-12-07'},{'thsCode':'000001.SZ','endDate':'2026-12-08'}]}}
    monkeypatch.setattr(b.liangmai,'call',sample)
    params={'date':'2026-12-08'}
    assert asyncio.run(b.query('lhb_daily',params,True,'600198'))['rows']==[{'thsCode':'600198.SH','endDate':'2026-12-08'}]
    assert asyncio.run(b.query('lhb_daily',params,True,'600519'))['status']=='empty'
    assert asyncio.run(b.query('lhb_daily',params,False,'600519'))['rows']==[]
    assert asyncio.run(b.query('lhb_daily',params))['status']=='untested'


def test_old_cached_empty_wrapper_is_not_shown_as_one_stock():
    saved={'api':'sector_detail_list','status':'ready','total_rows':1,'rows':[{'sector_name':'交通','count':0,'stocks':[]}]}
    result=b.cached_display(saved)
    assert result['status']=='empty' and result['total_rows']==0 and not result['rows']
    assert b.table_data({'group':[{'score':0}],'another':[]})==[{'group':[{'score':0}],'another':[]}]


def test_query_only_returns_meaningful_rows_and_cleans_mapped_headers(tmp_path,monkeypatch):
    monkeypatch.setattr(b,'ROOT',tmp_path)
    async def call(*args,**kwargs):return {'ok':True,'data':{'colNameList':['date1','dmqx','password'],'contentList':[['20261208',0,'private']]}}
    monkeypatch.setattr(b.liangmai,'call',call)
    result=asyncio.run(b.query('anomaly_emotion_cycle',{},True))
    assert result['total_rows']==1 and result['rows']==[{'date1':'20261208','dmqx':0}]

def test_all_factor_flat_gateway_preserves_supplied_metric_values():
    rows,_=b.factor_rows('factors_all',{'code':'600198','factors':{'pe_ttm':0,'roe_ttm':0.1}})
    assert rows[0]['pe_ttm']==0 and rows[0]['roe_ttm']==0.1

def test_event_endpoint_remains_available_for_verified_historical_data():
    sample={'sample_date':'2026-09-18','params':{'tradeDate':'2026-09-18'},'status':'ready','rows_or_keys':7}
    item={'api':'risk_share_reduction','audit':{'status':'empty','rows_or_keys':0},'verified_history':sample}
    full={'items':[item]}
    result=b.visible_catalog(full,{})
    assert result['items'][0]['audit']['status']=='historical'
    assert result['items'][0]['sample_params']==sample['params']
    assert result['counts']['historical']==1 and result['counts']['ready']==0

def test_verified_research_endpoint_survives_empty_intraday_event_collection():
    item={'api':'anomaly_emotion_cycle','audit':{'status':'ready','tested_at':'2026-12-09T10:00:00+08:00','rows_or_keys':20}}
    latest={'status':'empty','rows_or_keys':0,'per_sample':True,'tested_at':'2026-12-09T10:30:00+08:00'}
    visible=b.visible_catalog({'items':[item]},{item['api']:latest})['items']
    assert visible[0]['audit']['rows_or_keys']==20
    assert visible[0]['recent_collection']['status']=='empty'

async def test_research_read_matches_exact_auction_params_and_shows_newer_local_denial(tmp_path,monkeypatch):
    from app.chart_feed import market_snapshots
    from app.services import research_receipts
    from app.services.data_evidence import SH
    from datetime import datetime
    monkeypatch.setattr(b,'ROOT',tmp_path/'research')
    monkeypatch.setattr(market_snapshots,'archive_store',market_snapshots.SnapshotStore(tmp_path/'warehouse'))
    calls=[]
    async def receipt(day,key):
        calls.append((day,key))
        return [dict(status='error',payload={'error_code':'429','remote_calls':0},fetched_at=datetime(2026,12,11,9,38,tzinfo=SH)),
                dict(status='ready',payload=[{'time':day,'code':'000001','period':0,'type':1,'qczf':1}],
                     fetched_at=datetime(2026,12,11,9,26,tzinfo=SH))]
    monkeypatch.setattr(research_receipts,'history',receipt)
    params={'tradeDate':'2026-12-11','type':'1','period':'0'}
    row=await b.query('auction_morning_grab_amount',params,context_day='2026-12-11')
    assert row['total_rows']==1 and row['receipt_origin']=='wb_evidence_history'
    assert row['last_attempt']['state']=='local_limited' and row['fetched_at'].endswith('09:26:00+08:00')
    other=await b.query('auction_morning_grab_amount',{**params,'period':'1'},context_day='2026-12-11')
    assert other['receipt_state']=='uncollected' and len(calls)==1
    with pytest.raises(ValueError):
        await b.query('auction_morning_grab_amount',params,context_day='2026-12-10')


def test_displayed_wire_parameters_match_runtime_and_keep_documented_total():
    from app.liangmai.contracts import ENDPOINTS
    for api,item in b.CATALOG.items():
        assert set(p['name'] for p in item['params'])==set(ENDPOINTS[api]['params'])
    assert b.CATALOG['idx_bars_history']['compatibility']
    assert b.CATALOG['kline_history']['compatibility']


def test_native_compatible_bars_read_only_matching_symbol_window_source_and_adjustment(tmp_path,monkeypatch):
    from app.services import research_bars as rb
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    monkeypatch.setenv('GUANMAI_INDEX_BARS_ROOT',str(tmp_path/'indices'))
    def native(path):
        assert path==tmp_path/'indices/date=2026-12-10/000001-5m.parquet'
        rows=[dict(date='2026-12-10',code='000001',time='2026-12-10 '+t,source=source,open=3,high=3,low=3,close=3)
               for t,source in [('09:35:00','idx_bars_history'),('09:40:00','synthetic')]]
        return rows,dict(observed_at='2026-12-10T16:10:00+08:00')
    monkeypatch.setattr(rb,'_read_file',native)
    p={'index_full':'000001.SH','interval':'5','cq':'n','st':'20261210093000','et':'20261210094000','lt':48}
    r=rb.read('idx_bars_history',p,'2026-12-10')
    assert r['status']=='partial' and r['total_rows']==1 and r['missing_times']==['09:40:00']
    assert not rb.read('idx_bars_history',{**p,'cq':'f'},'2026-12-10')
    assert not rb.read('idx_bars_history',p,'2026-12-09')
    assert not rb.read('idx_bars_history',{**p,'index_full':'000001.SZ'},'2026-12-10')


def test_native_ticks_require_matching_packet_and_never_return_other_day(tmp_path,monkeypatch):
    from app.services import research_bars as rb
    from datetime import datetime
    from app.services.data_evidence import SH
    import gzip,json
    day='2026-12-09';code='601579'
    monkeypatch.setenv('GUANMAI_HISTORY_REPAIR_ROOT',str(tmp_path))
    monkeypatch.setenv('GUANMAI_DATAHUB_CACHE_ROOT',str(tmp_path/'hub'))
    folder=tmp_path/'raw/market_tick_history'/(day+'_'+day)/code
    folder.mkdir(parents=True)
    p=dict(ts_code=code,trade_date=day)
    packet=dict(dataset='market_tick_history',source_api='market_tick_history',params=p,received_at=datetime(2026,12,10,tzinfo=SH).isoformat(),
                data=[dict(d=day,t='09:31:00',p=13,v=10,ts=-1),dict(d='2026-12-08',t='09:31:00',p=10,v=9)])
    with gzip.open(folder/'001.json.gz','wt') as f:json.dump(packet,f)
    with gzip.open(folder/'002.json.gz','wt') as f:json.dump({**packet,'source_api':'market_tick_today'},f)
    r=rb.read('market_tick_history',p,day)
    assert r['status']=='partial' and r['total_rows']==1 and r['excluded_rows']==1
    assert r['rows'][0]['ts']==-1 and r['source_api']=='market_tick_history'
    assert rb.read('market_tick_history',p,'2026-12-10') is None
    assert rb.read('market_tick_history',{**p,'ts_code':'000001'},day) is None


def test_local_one_minute_detail_does_not_claim_other_sources_or_ignore_lt(tmp_path,monkeypatch):
    from app.services import research_bars as rb
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path))
    rows=[dict(date='2026-12-10',code='600198',source=kind,time='2026-12-10 '+t,close=price)
          for t,kind,price in [('09:31:00','kline_vip_history',5),('09:32:00','kline_history',6),('09:33:00','kline_vip_history',7)]]
    monkeypatch.setattr(rb,'_read_file',lambda path:(rows,{'observed_at':'2026-12-10T16:10:00+08:00'}))
    args=dict(full_code='600198.SH',interval='1',cq='n',lt=2,st='20261210093000',et='20261210093300')
    r=rb.read('kline_vip_history',args,'2026-12-10')
    assert r['status']=='partial' and r['missing_times']==['09:32:00'] and [x['c'] for x in r['rows']]==[7]

def test_visibility_description_uses_the_stored_real_rows_for_compatibility_sources():
    item={'api':'kline_history','audit':{'status':'local','rows_or_keys':48}}
    visible=b.visible_catalog({'items':[item]},{})['items'][0]
    assert visible['availability']=='本地已核验来源，留存 48 条'


def test_prior_confirmed_quarter_keeps_entry_and_exposes_current_failure(tmp_path):
    path=tmp_path/'interface_audit.json'
    row=dict(api='holding_institution_summary',status='ready',http_status=200,
             rows_or_keys=5523,fields=['cgbl','cgsl'],params={'year':'2025','quarter':'4'},
             tested_at='2026-09-21T14:20:58+08:00')
    path.write_text(json.dumps(dict(total=1,completed=1,items=[row])))
    prior=b._past_measurements(((str(path),1,1),))[row['api']]
    assert prior['sample_date']=='2025-12-31' and prior['origin']=='audit_measurement'
    assert prior['details_verified'] is False and prior['count_kind']=='legacy_measurement'
    failed=dict(status='error',code='network_error',tested_at='2026-12-11T10:28:53+08:00',rows_or_keys=0)
    latest=b.visible_catalog({'items':[dict(api=row['api'],audit=failed,verified_history=prior)]},{})
    assert latest['counts']['ready']==0 and latest['counts']['historical']==1
    item=latest['items'][0]
    assert item['recent_collection']==failed and item['audit']['rows_or_keys']==5523
    assert item['sample_params']=={'year':'2025','quarter':'4'} and not latest['disabled']


def test_verified_empty_auction_retains_its_own_business_date():
    api='auction_one_word_limit'
    sample=dict(status='ready',sample_date='2026-12-11',params={'tradeDate':'2026-12-11'},verified_zero=True,
                rows_or_keys=0,details_verified=True,origin='audit_sample')
    request=dict(status='empty',rows_or_keys=0,http_status=200,params={'tradeDate':'2026-12-11'})
    def classify(a,s):
        return b.visible_catalog({'items':[dict(api=api,audit=a,verified_history=s)]},{})
    current=classify(request,sample)['items'][0]
    assert current['audit']['status']=='local' and '0 只' in current['availability']
    other=classify({**request,'params':{'tradeDate':'2026-12-10'}},sample)['items'][0]
    assert other['audit']['status']=='historical' and other['audit']['sample_date']=='2026-12-11'
    assert other['recent_collection']['params']['tradeDate']=='2026-12-10'
    assert not classify(request,None)['items'] and not classify(request,{**sample,'details_verified':False})['items']
