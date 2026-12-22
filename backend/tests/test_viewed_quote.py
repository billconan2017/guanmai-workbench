import asyncio
import os
from datetime import datetime, timedelta
import pytest
from app.services import viewed_quote as view

DAY='2026-12-09'
NOW=datetime(2026,12,9,9,40,tzinfo=view.SH)
CODE='600198'


@pytest.fixture
def feed(monkeypatch):
    clock=[NOW]
    mono=[100.]
    calls=[]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock[0]
    monkeypatch.setattr(view,'datetime',Clock)
    class T:
        @staticmethod
        def monotonic():return mono[0]
    monkeypatch.setattr(view,'time',T)
    monkeypatch.setattr(view,'_cache',view.OrderedDict())
    monkeypatch.setattr(view,'_inflight',{})
    monkeypatch.setattr(view,'_view_batches',{})
    monkeypatch.setattr(view,'_backoff_until',0)
    monkeypatch.setattr(view,'_single_next',0)
    monkeypatch.setattr(view,'_single_recent',view.OrderedDict())
    async def archive(rows):pass
    monkeypatch.setattr(view,'archive',archive)
    async def no_saved(*args):return None
    monkeypatch.setattr(view,'archived_snapshot',no_saved)
    async def calendar(day):return 'open','2026-12-08'
    monkeypatch.setattr(view,'trading_day',calendar)
    row=dict(dm=CODE,p=8.26,yc=7.51,o=7.15,h=8.26,l=7.15,t=NOW.isoformat())
    response={'ok':True,'data':[row]}
    async def call(api,params,ttl):
        calls.append((api,params,ttl))
        await asyncio.sleep(0)
        return response
    monkeypatch.setattr(view.liangmai,'call',call)
    return clock,mono,calls,response


async def test_current_viewers_share_and_refresh(feed):
    clock,mono,calls,response=feed
    a,b=await asyncio.gather(view.get(CODE),view.get(CODE))
    assert a['previous_session']=='2026-12-08' and a['poll_after_seconds']==10
    assert a==b and a['state']=='fresh' and a['quote_at']==NOW.isoformat()
    assert (a['open'],a['high'],a['low'],a['prev_close'])==(7.15,8.26,7.15,7.51)
    await view.get(CODE)
    assert calls==[('market_quote_multi',{'stock_codes':CODE},0)]
    mono[0]+=10; clock[0]+=timedelta(seconds=10)
    await view.get(CODE)
    assert len(calls)==2


async def test_burst_views_are_all_served_in_twenty_code_batches(feed,monkeypatch):
    batches=[]
    async def quote(api,params,ttl):
        assert api=='market_quote_multi' and view.watched_chart.get()
        codes=params['stock_codes'].split(',')
        batches.append(codes)
        return dict(ok=True,data=[dict(dm=c,p=10,yc=9,o=10,h=11,l=9,t=NOW.isoformat()) for c in codes])
    monkeypatch.setattr(view.liangmai,'call',quote)
    codes=[f'{n:06d}' for n in range(1,44)]
    rows=await asyncio.gather(*(view.get(c) for c in codes+codes))
    assert [len(b) for b in batches]==[20,20,3]
    assert all(r['state']=='fresh' for r in rows)
    assert [r['code'] for r in rows]==codes+codes
    assert not view._inflight and not view._view_batches and not view.watched_chart.get()


async def test_stale_and_unavailable_are_never_mislabeled(feed):
    clock,mono,calls,response=feed
    await view.get(CODE)
    mono[0]+=10; clock[0]+=timedelta(seconds=25)
    assert (await view.get(CODE))['state']=='delayed'
    mono[0]+=10
    response['data'][0].update(p=7.7,t=(NOW-timedelta(seconds=2)).isoformat())
    data=await view.get(CODE)
    assert data['price']==8.26 and data['quote_at']==NOW.isoformat()
    response.clear();response.update(ok=False,_meta={'retryAfterSeconds':60})
    mono[0]+=10
    assert (await view.get(CODE))['poll_after_seconds']==60
    count=len(calls)
    mono[0]+=10
    assert (await view.get(CODE))['poll_after_seconds']==50 and len(calls)==count
    assert (await view.get('000001'))['state']=='unavailable'


async def test_session_and_history_do_not_call_provider(feed):
    clock,mono,calls,response=feed
    for hm,phase in [(('08','17'),'preopen'),(('09','25'),'preopen'),(('11','30'),'break'),(('15','00'),'closed')]:
        clock[0]=NOW.replace(hour=int(hm[0]),minute=int(hm[1]))
        result=await view.get(CODE)
        assert result['session']==phase and not result['active'] and result['price'] is None
    assert (await view.get(CODE,'2026-12-08'))['session']=='historical'
    assert not calls
    assert view.session(DAY,NOW,'unknown')=='unknown'
    assert view.session(DAY,NOW,'closed')=='closed'
    assert view.session(DAY,NOW.replace(hour=9,minute=20),'open')=='auction'


async def test_invalid_identity_future_and_saturated_queries(feed):
    clock,mono,calls,response=feed
    response['data'][0]['t']=(NOW+timedelta(seconds=1)).isoformat()
    assert (await view.get(CODE))['state']=='unavailable'
    await asyncio.gather(*[view.get(n) for n in ('000001','000002','000003','000004')])
    assert len(calls)==3
    assert calls[-1][1]['stock_codes']=='000001,000002,000003,000004'
    row={'code':CODE,'p':2,'yc':1,'t':NOW.isoformat(),'h':1,'l':2,'o':1}
    assert view.normalized(row,NOW,'000002') is None
    assert view.normalized(row,NOW,CODE)['high'] is None



async def test_previous_session_uses_exchange_calendar(monkeypatch):
    async def stored():return ['2026-12-04','2026-12-07','2026-12-08']
    monkeypatch.setattr(view,'_calendar',None)
    monkeypatch.setattr(view,'stored_calendar',stored)
    assert await view.trading_day('2026-12-07')==('open','2026-12-04')
    assert await view.trading_day('2026-12-08')==('open','2026-12-07')
    assert await view.trading_day('2026-12-05')==('closed',None)
    assert view.poll_delay('break', NOW.replace(hour=11,minute=30))==5400
    assert view.poll_delay('preopen', NOW.replace(hour=9,minute=25))==300


async def test_active_batch_priority_partial_and_shared_display(feed,monkeypatch):
    clock,mono,calls,response=feed
    positions=[{'code':CODE,'shares':100},{'code':'000100','shares':100,'closed_at':DAY}]
    orders=[{'code':CODE,'at':DAY+' 10:00'}, {'code':'000002','at':DAY+' 10:05'},
            {'code':'000001','at':'2026-12-08 14:30'}]
    codes=view.tracked_codes(positions,orders,DAY)
    assert codes==[CODE,'000002']
    assert len(view.tracked_codes([dict(code=f'{n:06}',shares=100) for n in range(30)],orders,DAY))==20
    written=[]
    async def archive(rows):written.extend(rows)
    monkeypatch.setattr(view,'archive',archive)
    response.update(ok=False,code='partial_data')
    task=view.start_refresh(DAY,codes,mono[0])
    data=await view.get(CODE)
    await task
    assert [c for c in calls if c[0]=='market_quote_multi']==[('market_quote_multi',{'stock_codes':','.join(codes)},0)]
    assert [c for c in calls if c[0]=='market_quote']==[('market_quote',{'ts_code':'000002'},0)]
    assert data['state']=='fresh' and (await view.get('000002'))['state']=='unavailable'
    assert [r['code'] for r in written]==[CODE] and written[0]['stamp']==NOW
    mono[0]+=10; clock[0]+=timedelta(seconds=24)
    await view.start_refresh(DAY,codes,mono[0])
    assert len(written)==1 and (await view.get(CODE))['state']=='delayed'


async def test_collect_offhours_and_backoff_avoid_data_access(feed):
    clock,mono,calls,response=feed
    clock[0]=NOW.replace(hour=12)
    assert await view.collect()>100
    assert not calls


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated postgres only')
async def test_archived_observations_unique_and_keep_first_seen():
    from sqlalchemy import text
    from app.database import engine
    row=dict(code=CODE,day=NOW.date(),stamp=NOW,seen=NOW,price=8.26,prev_close=7.51,pct=9.9867,
             open=7.15,high=8.26,low=7.15,source='market_quote_multi')
    try:
        await view.archive([row,dict(row,seen=NOW+timedelta(seconds=2))])
        async with engine.connect() as conn:
            stored=(await conn.execute(text('SELECT price,observed_at FROM wb_quote_observations WHERE code=:c AND quote_at=:t'),
                                       dict(c=CODE,t=NOW))).all()
        assert len(stored)==1 and float(stored[0].price)==8.26 and stored[0].observed_at==NOW
    finally:
        async with engine.begin() as conn:
            await conn.execute(text('DELETE FROM wb_quote_observations WHERE code=:c AND quote_at=:t'),dict(c=CODE,t=NOW))
        await engine.dispose()

async def test_chart_snapshot_during_break_and_provider_outage_does_not_become_live(feed,monkeypatch):
    clock,mono,calls,response=feed
    saved_at=NOW.replace(hour=10,minute=0,second=0)
    async def saved(code,day,previous,now):
        return dict(code=code,day=day,previous_session=previous,state='archived',price=7.8,
                    quote_at=saved_at.isoformat(),observed_at=saved_at.isoformat())
    monkeypatch.setattr(view,'archived_snapshot',saved)
    clock[0]=NOW.replace(hour=12)
    lunch=await view.get(CODE)
    assert not calls and lunch['session']=='break' and lunch['state']=='closed' and lunch['price'] is None
    assert lunch['chart_snapshot']['quote_at']==saved_at.isoformat()
    clock[0]=NOW.replace(hour=13,minute=10)
    response.update(ok=False,data=[])
    unavailable=await view.get(CODE)
    assert unavailable['state']=='unavailable' and unavailable['chart_snapshot']['state']=='archived'
    clock[0]=NOW.replace(hour=15,minute=5)
    closing=await view.get(CODE)
    assert not closing['active'] and closing['chart_snapshot']['previous_session']=='2026-12-08'
    assert (await view.get(CODE,'2026-12-08'))['chart_snapshot'] is None

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='isolated postgres only')
async def test_saved_chart_snapshot_uses_latest_complete_contemporaneous_quote(monkeypatch):
    from sqlalchemy import text
    from app.database import engine
    code='600197'
    monkeypatch.setattr(view,'_chart_cache',view.OrderedDict())
    def row(stamp,delay,**changes):
        return dict(dict(code=code,day=NOW.date(),stamp=stamp,seen=stamp+timedelta(seconds=delay),
                    price=8.26,prev_close=7.51,pct=9.9867,open=7.15,high=8.26,low=7.15,
                    source='market_quote_multi'),**changes)
    try:
        await view.archive([row(NOW.replace(hour=9,minute=20),1),row(NOW,2),
            row(NOW+timedelta(minutes=1),2,open=None),
            row(NOW+timedelta(minutes=2),21),row(NOW.replace(hour=13),1)])
        morning=await view.archived_snapshot(code,DAY,'2026-12-08',NOW.replace(hour=12))
        assert morning['quote_at']==NOW.isoformat() and morning['state']=='archived'
        assert morning['observed_at']==(NOW+timedelta(seconds=2)).isoformat()
        assert morning['prev_close']==7.51 and morning['open']==7.15
    finally:
        async with engine.begin() as conn:
            await conn.execute(text('DELETE FROM wb_quote_observations WHERE trade_date=:day AND code=:code'),
                               {'day':NOW.date(),'code':code})
        await engine.dispose()

async def test_single_fallback_is_request_bound_newer_and_archived_separately(feed,monkeypatch):
    clock,mono,calls,_=feed
    old=NOW-timedelta(seconds=33)
    def quote(stamp):return dict(p=8.26,yc=7.51,o=7.15,h=8.26,l=7.15,pc=9.99,t=stamp.isoformat())
    async def request(api,params,ttl):
        calls.append((api,params))
        return {'ok':True,'data':dict(quote(NOW)) if api=='market_quote' else [dict(quote(old),dm=CODE)]}
    saved=[]
    async def archive(rows):saved.extend(rows)
    monkeypatch.setattr(view.liangmai,'call',request)
    monkeypatch.setattr(view,'archive',archive)
    data=await view.get(CODE)
    assert data['state']=='fresh' and data['source']=='market_quote'
    assert data['quote_at']==NOW.isoformat() and saved[0]['code']==CODE and saved[0]['source']=='market_quote'
    assert calls==[('market_quote_multi',{'stock_codes':CODE}),('market_quote',{'ts_code':CODE})]
    mono[0]+=10;clock[0]+=timedelta(seconds=10)
    await view.get(CODE)
    assert len([r for r in calls if r[0]=='market_quote'])==1


@pytest.mark.parametrize('patch',[
    {'dm':'000001'},{'t':(NOW-timedelta(seconds=25)).isoformat()},{'t':(NOW+timedelta(seconds=1)).isoformat()},
    {'o':None},{'h':6.1},{'pc':1.2}])
async def test_single_fallback_rejects_wrong_stale_future_or_inconsistent_quotes(feed,monkeypatch,patch):
    async def request(api,params,ttl):
        good={'p':8.26,'yc':7.51,'o':7.15,'h':8.26,'l':7.15,'pc':9.99,'t':NOW.isoformat()}
        return {'ok':True,'data':[] if api=='market_quote_multi' else {**good,**patch}}
    monkeypatch.setattr(view.liangmai,'call',request)
    assert (await view.get(CODE))['state']=='unavailable'


@pytest.mark.parametrize('result',[
    {'code':'partial_data','_meta':{'batchErrors':[429]}},
    {'code':'partial_data','_meta':{'retryAfterSeconds':25}},
    {'code':403}])
async def test_single_fallback_skips_rate_and_auth_failures(feed,monkeypatch,result):
    clock,mono,calls,_=feed
    async def request(api,params,ttl):
        calls.append(api);return {'ok':False,**result}
    monkeypatch.setattr(view.liangmai,'call',request)
    assert (await view.get(CODE))['state']=='unavailable'
    assert calls==['market_quote_multi']


async def test_single_fallback_never_fans_out_or_runs_during_auction(feed,monkeypatch):
    clock,mono,calls,_=feed
    async def missing(api,params,ttl):
        calls.append((api,params));return {'ok':True,'data':[]}
    monkeypatch.setattr(view.liangmai,'call',missing)
    clock[0]=NOW.replace(hour=9,minute=20)
    await view.refresh(DAY,[CODE,'000001'],mono[0])
    assert len(calls)==1
    clock[0]=NOW
    await view.refresh(DAY,[CODE,'000001'],mono[0])
    await view.refresh(DAY,['000002','000003'],mono[0])
    assert len([x for x in calls if x[0]=='market_quote'])==1
    mono[0]+=10
    await view.refresh(DAY,[CODE,'000001'],mono[0])
    single_codes=[x[1]['ts_code'] for x in calls if x[0]=='market_quote']
    assert len(set(single_codes))==2 and len(single_codes)==2


def test_collector_can_stop_when_database_disconnects_during_unlock(monkeypatch):
    import asyncio
    from app.services import viewed_quote
    async def scenario():
        started=asyncio.Event()
        class Leader:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def execute(self,statement):
                if 'unlock' in str(statement):
                    raise ConnectionError('database stopped')
                return self
            def scalar(self):return True
            async def commit(self):pass
        class Engine:
            def connect(self):return Leader()
        async def collect():
            started.set()
            return 3600
        monkeypatch.setattr(viewed_quote,'engine',Engine())
        monkeypatch.setattr(viewed_quote,'collect',collect)
        job=asyncio.create_task(viewed_quote.run())
        await started.wait()
        job.cancel()
        done,_=await asyncio.wait([job],timeout=.5)
        assert job in done and job.cancelled()
    asyncio.run(scenario())
