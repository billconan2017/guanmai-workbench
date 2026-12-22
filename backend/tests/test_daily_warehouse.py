from app.services.daily_warehouse import inspect

def bar(day,**kw):return {'t':day,'o':10,'h':11,'l':9,'c':10,'v':100,'a':1000,**kw}
def test_missing_invalid_and_conflicting_bars_fail_closed():
 days=['2026-08-03','2026-08-04']
 assert inspect([bar(days[0])],days,days[0],days[-1])['missing']==[days[1]]
 assert inspect([bar(days[0]),bar(days[1],c=12)],days,*days)['status']=='invalid'
 assert inspect([bar(days[0]),bar(days[0],c=11)],days,*days)['status']=='conflict'
def test_explicit_suspension_and_future_bars():
 days=['2026-08-03','2026-08-04']
 r=inspect([bar(days[0]),bar(days[1],o=0,h=0,l=0,c=0,sf=1),bar('2026-08-05')],days,*days)
 assert r['status']=='complete' and r['present']==1 and r['suspended']==[days[1]]
 assert len(r['items'])==1

def test_snapshot_replacement_is_atomic_and_chart_cutoff_is_strict(tmp_path,monkeypatch):
 from app.services import daily_warehouse as dw
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=['2026-08-03','2026-08-04']
 full=dw.inspect([bar(d) for d in days],days,*days)
 dw.persist('000001',*days,full,[bar(d) for d in days],'kline_history')
 assert len(dw.read_series('000001','2026-08-04')['items'])==1
 short=dw.inspect([bar(days[1],c=11)],days,*days)
 dw.persist('000001',*days,short,[bar(days[1])],'kline_history')
 assert len(dw.read_series('000001','2026-08-05')['items'])==2
 dw.persist('000001',*days,{'status':'error','error_code':'500'})
 assert len(dw.read_series('000001','2026-08-05')['items'])==2
 assert dw.status(*days)['counts']=={'error':1}

import pytest
@pytest.mark.asyncio
async def test_batch_resumes_without_repeating_complete_symbols(tmp_path,monkeypatch):
 from app.services import daily_warehouse as dw
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=['2026-08-03','2026-08-04'];calls=[]
 async def universe(start,end):return {'sessions':days,'stocks':[{'code':'000001','full_code':'000001.SZ'}]}
 async def call(api,params,ttl=0,timeout=None):
  calls.append(api);return {'ok':True,'data':[bar(d) for d in days]}
 monkeypatch.setattr(dw,'universe',universe);monkeypatch.setattr(dw.liangmai,'call',call)
 first=await dw.collect_batch(*days,['000001'])
 assert first['items'][0]['status']=='complete'
 second=await dw.collect_batch(*days,['000001'])
 assert second['items'][0]['skipped'] and calls==['kline_history']

def test_verified_ipo_date_excludes_pre_listing_only():
 from app.services.daily_warehouse import apply_listing
 days=['2026-08-03','2026-08-04']
 r=inspect([bar(days[1])],days,*days)
 assert r['status']=='partial'
 assert apply_listing(r,'2026-08-04')['status']=='complete'
 assert apply_listing(r,'新股')['status']=='partial'
 assert apply_listing(inspect([bar(days[0])],days,*days),'2026-08-04')['status']=='partial'
 assert apply_listing(inspect([],days,*days),'2026-09-22')['status']=='not_applicable'

def test_chart_coverage_requires_listing_proof_and_sufficient_calendar():
 from app.services.enrichment import daily_coverage
 days=['2026-08-03','2026-08-04','2026-08-05']
 bars=[bar(d) for d in days[1:]]
 assert daily_coverage(bars,days,'2026-08-06')['missing']==['2026-08-03']
 r=daily_coverage(bars,days,'2026-08-06','2026-08-04')
 assert r['status']=='ready' and r['target']==2 and r['pre_listing_excluded']==1
 assert daily_coverage(bars,days,'2026-08-06','2020-01-01')['status']=='partial'

def test_pending_listing_requires_correlated_offering_proof():
 from app.services.daily_warehouse import apply_ipo_calendar
 days=['2026-09-18','2026-09-21'];r=inspect([],days,*days)
 offering={'sgrq':'2026-09-18','zqjkrq':'2026-09-22','ssrq':None}
 assert apply_ipo_calendar(r,offering,days[-1])['status']=='empty'
 assert apply_ipo_calendar(r,offering,days[-1],True)['status']=='not_applicable'
 assert apply_ipo_calendar(r,{**offering,'zqjkrq':None},days[-1],True)['status']=='empty'
 assert apply_ipo_calendar(r,offering,'2026-09-23',True)['status']=='empty'
 traded=inspect([bar(days[0])],days,*days)
 assert apply_ipo_calendar(traded,offering,days[-1],True)['status']=='partial'

@pytest.mark.asyncio
async def test_vip_failure_falls_back_then_verifies_pending_ipo(tmp_path,monkeypatch):
 from app.services import daily_warehouse as dw
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=['2026-09-18','2026-09-21'];calls=[]
 async def universe(start,end):return {'sessions':days,'stocks':[{'code':'001246','full_code':'001246.SZ'}]}
 async def call(api,params,ttl=0,timeout=None):
  calls.append(api)
  if api=='kline_vip_history':return {'ok':False,'code':500}
  data={'kline_history':[], 'basic_stock_instrument':{'ii':'001246','ei':'SZ','od':'新股'},
        'basic_ipo_calendar':[{'zqdm':'001246','sgrq':'2026-09-18','zqjkrq':'2026-09-22'}]}[api]
  return {'ok':True,'data':data}
 monkeypatch.setattr(dw,'universe',universe);monkeypatch.setattr(dw.liangmai,'call',call)
 r=await dw.collect_batch(*days,['001246'],retry=True)
 assert r['items'][0]['status']=='not_applicable'
 assert calls==['kline_vip_history','kline_history','basic_stock_instrument','basic_ipo_calendar']
 assert dw.read_series('001246','2026-09-22') is None

def test_wider_range_reuse_requires_full_calendar_coverage(tmp_path,monkeypatch):
 from app.services import daily_warehouse as dw
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=['2026-01-05','2026-08-03']
 payload=[bar(d) for d in days]
 dw.persist('300001',days[1],days[1],dw.inspect(payload,days,days[1],days[1]),payload,'kline_history')
 assert dw.reuse_cached('300001',days[0],days[-1],days)
 assert dw.status(*days)['counts']=={'complete':1}
 assert not dw.reuse_cached('002001',*days,days)
 assert dw.status(*days)['checked']==1
 # A proven IPO date can explain the earlier absent date; the first bar alone cannot.
 short=[bar(days[1])]
 dw.persist('301001',days[1],days[1],dw.inspect(short,days,days[1],days[1]),short,'kline_history')
 assert not dw.reuse_cached('301001',*days,days)
 assert dw.reuse_cached('301001',*days,days,{'ssrq':days[1]})

def test_growth_sme_priority_order():
 import importlib.util
 from pathlib import Path
 spec=importlib.util.spec_from_file_location('daily_driver',Path(__file__).resolve().parents[2]/'scripts/backfill_market_daily.py')
 driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver)
 assert sorted(['600001','003001','000001','301001','002001','300001'],key=driver.priority_key)==['300001','301001','002001','003001','000001','600001']

async def test_latest_chart_refresh_checks_dates_and_preserves_last_good_snapshot(tmp_path,monkeypatch):
 from app.services import daily_warehouse as dw
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=['2026-12-07','2026-12-08']
 rows=[bar(d) for d in [*days,'2026-12-09']]
 async def call(api,params,ttl,timeout=None):
  assert api=='market_bj_kline' and params['cq']=='f' and params['et']=='20261208'
  assert params['full_code']=='920021.BJ'
  return {'ok':True,'data':rows}
 monkeypatch.setattr(dw.liangmai,'call',call)
 result=await dw.refresh_chart_snapshot('920021',days[-1],days)
 assert [r['t'] for r in result['items']]==days
 rows.append(bar('2026-12-08',c=11))
 assert await dw.refresh_chart_snapshot('920021',days[-1],days) is None
 assert dw.read_series('920021','2026-12-09')['items']==result['items']

def test_new_endpoint_and_internal_gap_preserve_prior_daily_windows(tmp_path,monkeypatch):
 from app.services import daily_warehouse as dw
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=['2026-12-01','2026-12-02','2026-12-03','2026-12-04']
 def write(rows):
  with dw.connect() as c:dw.write_snapshot(c,'000001',rows,'kline_history',days[-1])
 original=[bar(d) for d in days[:3]]
 write(original)
 write([bar(days[-1],c=11)])
 assert dw.read_series('000001',days[-1])['items']==original
 assert dw.read_series('000001','2026-12-05')['items']==[bar(days[-1],c=11)]
 shifted=[bar(d,c=11) for d in (days[0],days[2],days[3])]
 write(shifted);write(shifted)
 with dw.connect() as c:assert len(dw.snapshot_rows(c,'000001'))==2
 assert dw.read_series('000001',days[-1])['items']==original
 assert dw.read_series('000001','2026-12-05')['items']==shifted
 write([bar(d,c=11) for d in days])
 with dw.connect() as c:assert len(dw.snapshot_rows(c,'000001'))==1
 assert dw.read_series('000001','2026-12-05')['count']==4

def test_daily_request_preserves_an_existing_wider_span(tmp_path,monkeypatch):
 from app.services import daily_warehouse as dw
 from datetime import date,timedelta
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=[(date(2020,1,1)+timedelta(days=i)).isoformat() for i in range(1001)]
 with dw.connect() as c:dw.write_snapshot(c,'600198',[bar(d) for d in days[:-1]],'kline_history',days[-2])
 assert dw.snapshot_length('600198',days[-1],days)==1001


def test_persist_records_dated_proof(tmp_path,monkeypatch):
    import json,sqlite3
    from app.services import daily_warehouse as dw
    monkeypatch.setattr(dw,'ROOT',tmp_path)
    days=['2026-12-07','2026-12-08']
    items=[dict(t=d,o=10,h=11,l=9,c=10.5,v=100,a=1000,pc=9.8,sf=None) for d in days]
    result={'items':items,'missing':[],'expected':2,'present':2,'suspended':[],
            'invalid_dates':[],'conflict_dates':[],'status':'complete'}
    dw.persist('600198',days[0],days[-1],result)
    with sqlite3.connect(tmp_path/'daily_unified.sqlite3') as db:
        detail=json.loads(db.execute("SELECT detail FROM checks WHERE code='600198'").fetchone()[0])
    assert detail['present']==2 and detail['present_dates']==days


@pytest.mark.asyncio
async def test_batch_collection_allows_queue_plus_upstream_budget(tmp_path,monkeypatch):
 """The shared wire slots/token bucket can queue a backfill call for tens of
 seconds; the default 25s budget must not turn that into deadline_exceeded."""
 from app.services import daily_warehouse as dw
 monkeypatch.setattr(dw,'ROOT',tmp_path)
 days=['2026-08-03','2026-08-04'];seen=[]
 async def universe(start,end):return {'sessions':days,'stocks':[{'code':'000001','full_code':'000001.SZ'}]}
 async def call(api,params,ttl=0,timeout=None):
  seen.append(timeout);return {'ok':True,'data':[bar(d) for d in days]}
 monkeypatch.setattr(dw,'universe',universe);monkeypatch.setattr(dw.liangmai,'call',call)
 result=await dw.collect_batch(*days,['000001'])
 assert result['items'][0]['status']=='complete'
 assert seen and all(t is not None and t>=60 for t in seen)
