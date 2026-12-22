from datetime import datetime,timedelta
from app.services import data_browser as browser
from app.services.data_evidence import SH
import pytest


@pytest.mark.asyncio
async def test_previous_report_is_readable_on_observation_day_after_fresh_query_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(browser,'ROOT',tmp_path)
    params={'ts_code':'600198'}
    api='corp_profile'
    key=browser.key_for(api,params)
    yesterday=datetime.now(SH)-timedelta(days=1)
    day=yesterday.date().isoformat()
    sample={'api':api,'params':params,'status':'ready','shape_checked':True,'fetched_at':yesterday.isoformat(),
            'requested_date':None,'rows':[{'name':'sample'}],'total_rows':1,'first_date':'2020-01-01'}
    browser.store(key,sample)
    async def limited(*args,**kwargs):
        return {'ok':False,'code':429,'_meta':{'remoteCalls':0,'retryAfterSeconds':12,'budgetScope':'opening_30m'}}
    monkeypatch.setattr(browser.liangmai,'call',limited)
    failed=await browser.query(api,params,refresh=True)
    assert failed['last_attempt']['state']=='local_limited' and failed['last_attempt']['remote_calls']==0
    found=await browser.query(api,params,context_day=day)
    assert found['rows']==sample['rows'] and found['observed_day']==day
    assert found['first_date']=='2020-01-01' and found['last_attempt'] is None
    other=await browser.query(api,{'ts_code':'000001'},context_day=day)
    assert other['total_rows']==0
    boundary=await browser.query(api,params,context_day=(yesterday-timedelta(days=1)).date().isoformat())
    assert boundary['total_rows']==0


def test_audit_stock_counts_and_wire_date_fields():
    from app.services.interface_audit import inspect_response
    empty={'todayList':[],'dtCount':0,'zt1Count':0,'zt2Count':0}
    assert inspect_response('auction_one_word_limit',{'ok':True,'data':empty},'2026-12-11')['rows_or_keys']==0
    old=browser.cached_display({'api':'auction_one_word_limit','rows':[empty],'total_rows':1,'shape_checked':True})
    assert old['status']=='empty' and old['total_rows']==0 and old['auction_counts']['zt1Count']==0
    ticks=[{'d':'2026-12-11','t':'09:15:02','p':8}]
    assert inspect_response('market_tick_today',{'ok':True,'data':ticks},'2026-12-11')['last_date']=='2026-12-11'
    reports=[{'jzrq':'2026-09-30','plrq':'2026-10-30','btsr':1234}]
    assert inspect_response('finance_income_statement',{'ok':True,'data':reports},'2026-12-11')['last_date']=='2026-10-30'


def test_undated_audit_sample_cannot_impersonate_a_prior_session(tmp_path,monkeypatch):
    from app.services import audit_samples
    monkeypatch.setenv('GUANMAI_AUDIT_SAMPLE_ROOT',str(tmp_path))
    data={'p':8.1,'t':'2026-12-10 15:00:00'}
    params={'ts_code':'600198'}
    meta={'status':'ready','first_date':'2026-12-10','last_date':'2026-12-10'}
    audit_samples.save('market_quote',params,data,meta,'2026-12-11','2026-12-11T10:00:00+08:00')
    assert audit_samples.read('market_quote')['first_date']=='2026-12-10'
    for day in ['2026-12-10','2026-12-11']:
        assert audit_samples.read('market_quote',params,day) is None
