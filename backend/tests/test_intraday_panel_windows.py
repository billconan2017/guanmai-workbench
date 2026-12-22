import asyncio
from datetime import datetime,timedelta
import pytest
from pathlib import Path

from app.chart_feed import market_snapshots as ms, panel_windows as windows
from app.chart_feed.snapshot_jobs import SnapshotJobs
from app.services.data_evidence import SH
from app.services.market_panels import PANEL_SOURCES, panel_sources

DAY='2026-12-11'
def at(hm,day=DAY):
    return datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SH)
def payload(api,stamp):
    if api=='flow_sector_map' or api=='flow_csrc_industry':
        return [dict(t=stamp.strftime('%Y-%m-%d%H:%M:%S'),mc='板块',dm='BK001',net3=150,ac3=1)]
    if api in ('flow_main_inflow_rate_rank','flow_main_inflow_rank'):
        return [dict(t=stamp.strftime('%Y-%m-%d%H:%M:%S'),mc='标的',dm='600198',zljlr=12,zljlrl=9)]
    if api=='flow_main_consecutive':
        return [dict(t=stamp.strftime('%Y-%m-%d%H:%M:%S'),mc='标的',dm='600198',ts=3,jdjlr=12,jdjlrl=9)]
    if api=='flow_stock_stage_overview':
        return [dict(t=stamp.strftime('%Y-%m-%d%H:%M:%S'),mc='标的',dm='600198',jlrl3=6,jlrl5=4)]
    if api=='flow_net_inflow_rank':
        return [dict(t=stamp.strftime('%Y-%m-%d%H:%M:%S'),mc='标的',dm='600198',jlr=12,jlrl=9)]
    if api.startswith('monitor_'):
        return [dict(t=DAY,mc='标的',dm='sh600198',zdf=5,c=10,h=11,l=9,v=200,pv=100,zjf=2,
                     szday=4,flday=3,pzdf=12,phs=8)]
    return [dict(trade_date=DAY,dir='北向',tname='沪股通',netbuy=100)]

def test_slots_and_800_gateway_budget():
    slots=[at('00:00')+timedelta(minutes=i) for i in range(24*60)]
    for name,n in [('mood-snapshot',80),('capital-flow',48),('intraday-monitor',24)]:
        selected=[s for s in slots if windows.scheduled_slot(name,s)]
        assert len(selected)==n
        assert selected[0]==at('09:31') and at('13:01') in selected
        assert all(not (at('11:30')<s<at('14:59') and s<at('13:01') or s>at('14:59')) for s in selected)
        assert not windows.scheduled_slot(name,at('09:31','2026-12-12'))
    # northbound_flow_overview 已摘除（交易所自 2024-08-19 起停止披露北向实时净买入），
    # capital-flow 由 7 源降为 6 源；mood-snapshot 增补 stockpool_limit_down（跌停池）到 5 源。
    # 总预算 80*5 + 48*6 + 24*6 = 832。
    assert (80*len(PANEL_SOURCES['mood-snapshot'])+48*len(PANEL_SOURCES['capital-flow'])
            +24*len(PANEL_SOURCES['intraday-monitor']))==832

@pytest.mark.asyncio
async def test_session_windows_keep_last_on_failure_then_separate_eod(tmp_path):
    clock=[at('09:31:04')]
    offline=[False]
    calls=[]
    async def request(api,p):
        calls.append(api)
        return dict(ok=not offline[0],code='network_error' if offline[0] else 0,data=payload(api,clock[0]),_meta={'fetchedAt':clock[0].isoformat()})
    async def evidence(*args):return {}
    async def session(d):return {'state':'open'}
    async def calendar():return [DAY]
    store=ms.SnapshotStore(tmp_path)
    service=ms.MarketSnapshots(store,request=request,clock=lambda:clock[0],evidence=evidence,session=session,enqueue=lambda *_:{})
    jobs=SnapshotJobs(tmp_path,service.collect,clock=lambda:clock[0])
    await jobs.run_intraday('capital-flow',calendar)
    first=await service.get('capital-flow',DAY)
    assert (tmp_path/DAY/'intraday/0931/capital-flow-attempt.json').is_file()
    assert first['status']=='ready' and first['source_window']['kind']=='intraday'
    partition=tmp_path/DAY/'intraday/0931/capital-flow.parquet'
    old=partition.read_bytes()
    assert not store.path('capital-flow',DAY).exists()
    assert len(calls)==6
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==6
    clock[0]=at('09:36:04');offline[0]=True
    await jobs.run_intraday('capital-flow',calendar)
    second=await service.get('capital-flow',DAY)
    assert second['status']=='partial' and second['stale'] and len(second['source_errors'])==6 and second['gaps']
    assert second['source_window']['age_seconds']==300 and second['source_window']['at']==first['source_window']['at']
    assert second['stocks']==first['stocks'] and not (tmp_path/DAY/'intraday/0936/capital-flow.parquet').exists()
    clock[0]=at('11:45');await jobs.run_intraday('capital-flow',calendar)
    clock[0]=at('13:01');await jobs.run_intraday('capital-flow',lambda:asyncio.sleep(0,result=['2026-12-10','2026-12-14']))
    assert len(calls)==12
    clock[0]=at('15:35')
    await service.collect('capital-flow',DAY,daily=True)
    assert not (tmp_path/DAY/'capital-flow_eod.parquet').exists()
    assert (await service.get('capital-flow',DAY))['source_window']['kind']=='intraday'
    clock[0]=at('15:35:01');offline[0]=False
    await service.collect('capital-flow',DAY,daily=True)
    final=await service.get('capital-flow',DAY)
    assert final['source_window']['kind']=='eod' and final['status']=='ready' and final['source_window']['next_refresh_in'] is None
    assert (tmp_path/DAY/'capital-flow_eod.parquet').read_bytes()[:4]==b'PAR1'
    assert old==partition.read_bytes()

def test_latest_preserves_other_panels_and_will_not_move_backwards(tmp_path):
    windows.update_latest(tmp_path,DAY,'mood-snapshot',dict(attempt_at=at('09:34').isoformat(),slot='0934',at=at('09:34').isoformat()))
    windows.update_latest(tmp_path,DAY,'capital-flow',dict(attempt_at=at('09:31').isoformat(),slot='0931'))
    windows.update_latest(tmp_path,DAY,'mood-snapshot',dict(attempt_at=at('09:31').isoformat(),slot='0931'))
    latest=windows.read_latest(tmp_path,DAY)
    assert latest['mood-snapshot']['slot']=='0934' and latest['capital-flow']['slot']=='0931'

def test_early_budget_rotates_one_available_credit_without_touching_snapshot_reserve():
    r={'available':1}
    assert not windows.choose_opening('capital-flow',at('09:33'),{},{},r)  # minute%3==0 prefers mood
    assert windows.choose_opening('mood-snapshot',at('09:33'),{},{},r)=={'stockpool_limit_up'}
    assert windows.choose_opening('capital-flow',at('09:34'),{},{},r)=={'flow_sector_map'}
    assert windows.choose_opening('capital-flow',at('09:34'),{},dict(flow_sector_map=at('09:32').isoformat()),r)=={'flow_main_inflow_rate_rank'}
    assert windows.choose_opening('intraday-monitor',at('09:35'),{},{},r)=={'monitor_new_high'}
    assert not windows.choose_opening('capital-flow',at('09:35'),{},{},r)
    assert not windows.choose_opening('mood-snapshot',at('09:36'),{},{},{'available':0})

def test_pending_opening_source_reports_the_minute_retry_time():
    assert windows.next_in('capital-flow',at('09:32:40'),DAY,retry=True)==24
    assert windows.next_in('capital-flow',at('09:32:40'),DAY)==200

def test_future_provider_time_is_rejected_without_relabeling_as_retrieval_time():
    honest={'t':DAY+'09:33:08'}
    future={'t':DAY+'15:00:00'}
    assert windows.as_of_rows([honest,future],at('09:35'))==[honest]
    assert windows.as_of_rows([future],at('09:35')) is None
    assert windows.source_time('flow_sector_map',[honest],at('09:35'),DAY)==(at('09:33:08'),'source')
    assert windows.source_time('stockpool_limit_up',[{'date':DAY}],at('09:35'),DAY)==(at('09:35'),'receipt')


def test_board_windows_only_join_the_same_group_code_and_observation():
    base = dict(kind='industry', code='BK01', net_inflow=12, change_pct=1, window_days=3)
    raw = dict(t=DAY+'10:17:21', dm='BK01', net3=12, ac3=1, net5=0, ac5=-2, net10='3.5')
    received = at('15:35:08')
    sources = {'flow_csrc_industry': ([raw], received), 'flow_sector_map': ([dict(raw, net5=44)], received)}
    rows = ms.sector_flow_windows([base, dict(base, kind='concept'), dict(base, net_inflow=13)], sources, DAY)
    assert rows[0]['flow_windows'] == {
        '5': {'net_inflow': 0, 'change_pct': -2}, '10': {'net_inflow': 3.5, 'change_pct': None}}
    assert rows[1]['flow_windows']['5']['net_inflow'] == 44
    assert 'flow_windows' not in rows[2] and 'flow_windows' not in base
    for batch in ([raw, dict(raw, net5=1)], [dict(raw, t=DAY+'16:00:00')], [dict(raw, t='2026-10-01 10:00:00')]):
        assert ms.sector_flow_windows([base], {'flow_csrc_industry': (batch, received)}, DAY) == [base]


def test_sector_clock_uses_the_raw_partition_at_its_actual_precision():
    received = at('15:35')
    rows = [{'dm':'BK1','t':DAY+'10:17:21'}, {'dm':'BK2','t':DAY+'10:17:21'}]
    assert ms.sector_source_clock(rows, received, DAY) == {'source_at':at('10:17:21').isoformat()}
    rows += [{'dm':'BK1','t':DAY+'10:18'}, {'dm':'BK3','t':DAY+'10:18'},
             {'dm':'BK4','t':DAY}, {'dm':'BK5','t':DAY+'16:00:00'}]
    assert ms.sector_source_clock(rows, received, DAY) == {
        'source_at':None, 'source_at_by_code':{
            'BK2':at('10:17:21').isoformat(), 'BK3':DAY+'T10:18+08:00'}}

@pytest.mark.asyncio
async def test_partial_new_pool_is_not_labeled_as_stale(tmp_path):
    t=at('09:43:01')
    async def fetch(api,p):
        if api=='stockpool_limit_up':
            return dict(ok=True,code=0,data=[{'dm':'600198','mc':'样本','zf':10}],_meta={'fetchedAt':t.isoformat(),'remoteCalls':1})
        return dict(ok=False,code=429,_meta={'remoteCalls':0})
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=fetch,clock=lambda:t,
                    evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    await service.collect('mood-snapshot',DAY,intraday=True)
    body=await service.get('mood-snapshot',DAY)
    assert len(body['limit_up'])==1 and body['status']=='partial' and not body.get('stale')
    assert len(body['gaps'])==4

@pytest.mark.asyncio
async def test_prior_trading_day_reason_survives_a_deferred_round(tmp_path):
    at_time=[at('09:40:04')]
    async def request(api,p):
        return dict(ok=True,code=0,data=[{'t':'2026-12-1015:39:57','mc':'概念','dm':'BK001','net3':12}],_meta={'fetchedAt':at_time[0].isoformat(),'remoteCalls':1})
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=request,clock=lambda:at_time[0],
                evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    service.opening_budget=lambda _:dict(available=1)
    first=await service.collect('capital-flow',DAY,intraday=True)
    assert '2026-12-10' in first['source_errors']['flow_sector_map']
    at_time[0]=at('09:41:04')
    service.opening_budget=lambda _:dict(available=0)
    await service.collect('capital-flow',DAY,intraday=True)
    latest=windows.read_latest(tmp_path,DAY)['capital-flow']
    assert latest['last_source_outcomes']['flow_sector_map']['raw_rows']==1
    assert '2026-12-10' in (await service.get('capital-flow',DAY))['source_errors']['flow_sector_map']

@pytest.mark.asyncio
async def test_intraday_uses_one_rate_rank_reorders_amounts_and_rejects_prior_day(tmp_path):
    from app.services.market_panels import CAPITAL_AMOUNT, CAPITAL_RATE
    clock=[at('10:16:04')]
    calls=[]
    prior=False
    def row(code,amount,rate):
        stamp='2026-12-10' if prior else DAY
        return dict(dm=code,mc='股票'+code,t=stamp+'10:14:24',zljlr=amount,zljlrl=rate)
    async def request(api,params):
        calls.append(api)
        data=[row('000721',200,90),row('002162',900,60)] if api==CAPITAL_RATE else []
        return dict(ok=True,code=0,data=data,_meta=dict(fetchedAt=clock[0].isoformat(),remoteCalls=1))
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=request,clock=lambda:clock[0],
                evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    await service.collect('capital-flow',DAY,intraday=True)
    actual=await service.get('capital-flow',DAY)
    assert len(calls)==6 and CAPITAL_AMOUNT not in calls
    assert actual['source_availability'][CAPITAL_RATE]['present']
    assert actual['stock_ranking']==dict(source_api=CAPITAL_RATE,order_by='net_inflow',origin_order_by='main_net_rate',
        raw_rows=2,unique_codes=2,duplicate_rows=0,conflict_codes=[],quote_conflict_codes=[],row_count=2,batch_complete=True,complete=True,capture='gateway',amount_unit='元',rate_unit='%',source_at=at('10:14:24').isoformat())
    assert [(r['code'],r['rank'],r['net_inflow'],r['main_net_rate']) for r in actual['stocks']]==[
        ('002162',1,900,60),('000721',2,200,90)]
    assert all(r['source_api']==CAPITAL_RATE and r['source_at']==at('10:14:24').isoformat() for r in actual['stocks'])
    prior=True
    clock[0]=at('10:21:04')
    await service.collect('capital-flow',DAY,intraday=True)
    after=await service.get('capital-flow',DAY)
    assert after['stale'] and after['stocks']==actual['stocks']
    assert '2026-12-10' in after['source_errors'][CAPITAL_RATE]

@pytest.mark.asyncio
async def test_capped_sample_survives_outage_then_is_replaced_by_full_rank(tmp_path):
    from app.services.market_panels import CAPITAL_RATE
    t=[at('10:26:04')]
    row=dict(dm='600198',mc='测试',t=DAY+'10:14:24',zljlr=80,zljlrl=9)
    down=[True]
    async def fetch(api,params):
        return dict(ok=not down[0],code='network_error' if down[0] else 0,
                    data=[row,{**row,'dm':'000001','zljlr':110}] if api==CAPITAL_RATE else [],
                    _meta=dict(fetchedAt=t[0].isoformat(),remoteCalls=1,transport='ReadTimeout' if down[0] else None))
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=fetch,clock=lambda:t[0],
                evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    service.audit_sample=lambda *args:dict(rows=[row],truncated=True,total_rows=5303,fetched_at=at('10:17:04').isoformat())
    await service.collect('capital-flow',DAY,intraday=True)
    saved=await service.get('capital-flow',DAY)
    assert saved['stock_ranking']['capture']=='official_audit_sample' and not saved['stock_ranking']['complete']
    assert saved['stock_ranking']['source_order_prefix']==1 and saved['stock_ranking']['reported_total']==5303
    assert saved['source_window']['at']==at('10:14:24').isoformat() and saved['stocks'][0]['net_inflow']==80
    assert (tmp_path/DAY/'intraday/1026/capital-flow.parquet').is_file()
    t[0]=at('10:31:04');down[0]=False
    await service.collect('capital-flow',DAY,intraday=True)
    after=await service.get('capital-flow',DAY)
    assert after['stock_ranking']['complete'] and after['stock_ranking']['capture']=='gateway' and after['stocks'][0]['code']=='000001'
    assert 'source_order_prefix' not in after['stock_ranking']

@pytest.mark.asyncio
async def test_complete_response_removes_exact_duplicates_and_excludes_amount_conflicts(tmp_path):
    from app.services.market_panels import CAPITAL_RATE
    t=at('10:36:04')
    def bar(code,amount,rate,hm='10:18:19',pct=0):
        return dict(dm=code,mc=code,t=DAY+hm,zljlr=amount,zljlrl=rate,zdf=pct)
    raw=[bar('000001',100,7),bar('000001',100,7),bar('000001',90,5,'10:17:00'),
         bar('000002',50,3),bar('000002',51,3),bar('600198',33,4),bar('600198',33,4,pct=2),
         bar('000003',80,1),bar('000003',80,2)]
    async def fetch(api,params):
        return dict(ok=True,code=0,data=raw if api==CAPITAL_RATE else [],_meta=dict(fetchedAt=t.isoformat(),remoteCalls=1))
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=fetch,clock=lambda:t,
                evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    await service.collect('capital-flow',DAY,intraday=True)
    saved=await service.get('capital-flow',DAY);w=saved['stock_ranking']
    assert w['batch_complete'] and not w['complete'] and w['raw_rows']==9 and w['unique_codes']==4 and w['duplicate_rows']==5
    assert w['conflict_codes']==['000002','000003'] and w['quote_conflict_codes']==['600198']
    assert saved['status']=='partial' and any('000002' in gap for gap in saved['gaps'])
    assert [(r['code'],r['net_inflow'],r['change_pct']) for r in saved['stocks']]==[('000001',100,0),('600198',33,None)]

def test_legacy_partition_reuses_its_own_matching_raw_receipt_without_remote(tmp_path):
    from app.services.market_panels import CAPITAL_RATE
    import json
    at_time=at('10:31:16').isoformat()
    store=ms.SnapshotStore(tmp_path)
    row=dict(dm='600198',mc='测试',t=DAY+'10:18:19',zljlr=80,zljlrl=9)
    body=dict(day=DAY,status='partial',gaps=[],stock_ranking={'capture':'gateway','complete':False})
    stock=ms.Snapshot(at_time,body,{CAPITAL_RATE:([row,row],at_time)})
    store.write('capital-flow',DAY,stock,kind='intraday',slot='1036')
    root=tmp_path/DAY/'intraday';(root/'1031').mkdir()
    (root/'latest.json').write_text(json.dumps({'capital-flow':{'slot':'1036'}}))
    receipt=root/'1031'/'capital-flow-attempt.json'
    good=dict(source='gateway',verified=True,at=at_time,raw_rows=2,verified_rows=2)
    receipt.write_text(json.dumps({'source_receipts':{CAPITAL_RATE:good}}))
    restored=store.read('capital-flow',DAY).body
    assert restored['stock_ranking']['complete'] and restored['stock_ranking']['duplicate_rows']==1 and len(restored['stocks'])==1
    receipt.write_text(json.dumps({'source_receipts':{CAPITAL_RATE:{**good,'at':at('10:31:20').isoformat()}}}))
    assert not store.read('capital-flow',DAY).body['stock_ranking']['batch_complete']

@pytest.mark.parametrize('name,first_slot,second_slot',[
    ('capital-flow','10:31:16','10:36:04'),('mood-snapshot','10:31:16','10:34:01')])
def test_new_scheduled_slot_refreshes_previous_response_even_if_it_arrived_late(name,first_slot,second_slot):
    assert not windows.reusable_source(name,at(second_slot),at(first_slot))
    assert windows.reusable_source(name,at(second_slot),at(second_slot))
    assert windows.reusable_source(name,at(second_slot),at('10:33:05'))

@pytest.mark.asyncio
async def test_late_response_does_not_skip_next_job_but_repeated_same_slot_is_free(tmp_path):
    from app.services.market_panels import CAPITAL_RATE
    t=[at('10:31:16')]
    calls=[]
    async def fetch(api,params):
        calls.append(api)
        return dict(ok=True,code=0,data=payload(api,t[0]),_meta=dict(fetchedAt=t[0].isoformat(),remoteCalls=1))
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=fetch,clock=lambda:t[0],
                evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    await service.collect('capital-flow',DAY,intraday=True)
    t[0]=at('10:36:04')
    await service.collect('capital-flow',DAY,intraday=True)
    await service.collect('capital-flow',DAY,intraday=True)
    assert len(calls)==12 and calls.count(CAPITAL_RATE)==2
    current=await service.get('capital-flow',DAY)
    assert current['stock_ranking']['source_at']==at('10:36:04').isoformat()

def test_daytime_legacy_snapshot_cannot_shadow_the_intraday_feed(tmp_path):
    store=ms.SnapshotStore(tmp_path)
    name='mood-snapshot'
    legacy=ms.Snapshot(at('10:36').isoformat(),{'day':DAY,'gaps':[],'strong':['legacy']},{})
    store.write(name,DAY,legacy)
    assert store.read(name,DAY).body['snapshot_kind']=='intraday'
    live=ms.Snapshot(at('10:40').isoformat(),{'day':DAY,'gaps':[],'strong':['latest'],'snapshot_kind':'intraday'},{})
    store.write(name,DAY,live,kind='intraday',slot='1040')
    windows.update_latest(tmp_path,DAY,name,{'slot':'1040','attempt_at':live.checked_at})
    assert store.read(name,DAY).body['strong']==['latest']
    close=ms.Snapshot(at('15:36').isoformat(),{'day':DAY,'gaps':[],'strong':['closing'],'snapshot_kind':'eod'},{})
    store.write(name,DAY,close,kind='eod')
    assert store.read(name,DAY).body['strong']==['closing']


@pytest.mark.asyncio
async def test_each_timed_out_source_preserves_its_own_real_http_starts(tmp_path):
    from contextlib import asynccontextmanager
    from app.chart_feed.period_cache import PeriodCache
    class Gateway:
        async def chart_request(self,api,params,*,timeout,on_attempt):
            await asyncio.sleep(0)
            if api=='stockpool_limit_up':
                on_attempt()
                on_attempt()
            raise TimeoutError()
    cache=PeriodCache(gateway=Gateway())
    @asynccontextmanager
    async def no_slot(interactive):
        raise TimeoutError()
        yield
    class NeverAdmitted:
        take=staticmethod(no_slot)
    queued=PeriodCache(gateway=Gateway());queued.slots=NeverAdmitted()
    async def request(api,params):
        if api=='stockpool_strong':
            raise OSError('fixture')
        transport=queued if api=='stockpool_broken_board' else cache
        return await transport._request(api,params,18,False,chart=False)
    t=at('10:40:01')
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=request,clock=lambda:t,
             evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    await service.collect('mood-snapshot',DAY,intraday=True)
    report=windows.read_latest(tmp_path,DAY)['mood-snapshot']
    receipts=report['source_receipts']
    assert len(receipts)==5
    assert (receipts['stockpool_limit_up']['remote_calls'],receipts['stockpool_limit_up']['stage'])==(2,'http_started')
    assert len(receipts['stockpool_limit_up']['http_started_at'])==2
    assert (receipts['anomaly_emotion_cycle']['remote_calls'],receipts['anomaly_emotion_cycle']['stage'])==(0,'waiting_gateway')
    assert (receipts['stockpool_limit_down']['remote_calls'],receipts['stockpool_limit_down']['stage'])==(0,'waiting_gateway')
    assert (receipts['stockpool_broken_board']['remote_calls'],receipts['stockpool_broken_board']['stage'])==(0,'waiting_panel_slot')
    assert (receipts['stockpool_strong']['remote_calls'],receipts['stockpool_strong']['stage'])==(None,'unobserved')
    assert set(report['remote_attempted_at'])=={'stockpool_limit_up'}
    assert receipts['stockpool_limit_up']['code']=='timeout' and receipts['stockpool_limit_up']['transport']=='TimeoutError'

def test_transient_failures_earn_a_paced_retry_between_slots():
    entry=dict(retry_sources=['flow_csrc_industry'],attempt_at=at('10:18:12').isoformat())
    # 10:19 is not a capital-flow slot (10:16/10:21 are); a failed source retries there.
    assert windows.retry_slot('capital-flow',at('10:19:04'),entry)==at('10:19')
    # Same minute as the failed attempt: pace first.
    assert windows.retry_slot('capital-flow',at('10:18:40'),entry) is None
    # Scheduled slots and the opening window keep their own cadence.
    assert windows.retry_slot('capital-flow',at('10:21:04'),entry) is None
    assert windows.retry_slot('capital-flow',at('09:40:04'),entry) is None
    # Outside the session (lunch/weekend) nothing retries.
    assert windows.retry_slot('capital-flow',at('11:45:04'),entry) is None
    assert windows.retry_slot('capital-flow',at('10:19:04','2026-12-12'),entry) is None
    # A clean panel does not retry between slots.
    assert windows.retry_slot('capital-flow',at('10:19:04'),dict(attempt_at=at('10:16:12').isoformat())) is None
    # Legacy 429 error strings still qualify.
    assert windows.retry_slot('capital-flow',at('10:19:04'),
        dict(errors={'flow_sector_map':'量脉请求失败 (429)'},attempt_at=at('10:16:12').isoformat()))==at('10:19')
    # Retry countdown points at the next minute, not the next scheduled slot.
    assert windows.next_in('capital-flow',at('10:19:20'),DAY,retry=True)==40

@pytest.mark.asyncio
async def test_network_error_retries_offslot_and_recovers_without_waiting_for_next_slot(tmp_path):
    clock=[at('10:16:04')]
    offline=[True]
    calls=[]
    async def request(api,p):
        calls.append((clock[0].strftime('%H:%M'),api))
        if offline[0]:
            return dict(ok=False,code='network_error',_meta={'remoteCalls':1})
        return dict(ok=True,code=0,data=payload(api,clock[0]),_meta={'fetchedAt':clock[0].isoformat(),'remoteCalls':1})
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=request,clock=lambda:clock[0],
        evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    jobs=SnapshotJobs(tmp_path,service.collect,clock=lambda:clock[0],retryable=ms.panel_retry_ready)
    async def calendar():return [DAY]
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==6
    latest=windows.read_latest(tmp_path,DAY)['capital-flow']
    assert set(latest['retry_sources'])==set(windows.OPENING_PRIORITY['capital-flow'])|{
        'flow_main_consecutive','flow_stock_stage_overview','flow_net_inflow_rank'}
    # Same minute: paced retry refuses to burn another round.
    clock[0]=at('10:16:40')
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==6
    # Next non-slot minute: the failed sources retry immediately.
    clock[0]=at('10:17:04');offline[0]=False
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==12
    body=await service.get('capital-flow',DAY)
    assert body['status']=='ready' and not body.get('source_errors')
    assert not windows.read_latest(tmp_path,DAY)['capital-flow']['retry_sources']
    # A healthy panel no longer retries between slots.
    clock[0]=at('10:18:04')
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==12

@pytest.mark.asyncio
async def test_provider_retry_after_vetoes_the_offslot_retry(tmp_path):
    clock=[at('10:16:04')]
    calls=[]
    async def request(api,p):
        calls.append(api)
        return dict(ok=False,code='429',_meta={'remoteCalls':0,'retryAfterSeconds':135})
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=request,clock=lambda:clock[0],
        evidence=lambda *_:asyncio.sleep(0,result={}),session=lambda *_:asyncio.sleep(0,result={'state':'open'}),enqueue=lambda *_:{})
    jobs=SnapshotJobs(tmp_path,service.collect,clock=lambda:clock[0],retryable=ms.panel_retry_ready)
    async def calendar():return [DAY]
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==6
    clock[0]=at('10:17:04')
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==6  # provider Retry-After 135s still binding
    clock[0]=at('10:19:04')
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==12

@pytest.mark.asyncio
async def test_opening_retry_after_0931_round_does_not_crash_and_collects_at_0932(tmp_path):
    # Regression (2026-12-11 user replay): 09:31 collected with one failed source,
    # the 09:32 tick has no scheduled slot inside the opening window. The old
    # code compared a datetime against None and raised before any request.
    clock=[at('09:31:04')]
    calls=[]
    async def request(api,p):
        calls.append(api)
        ok=api!='flow_sector_map'
        return dict(ok=ok,code=0 if ok else 'network_error',
                    data=payload(api,clock[0]) if ok else [],
                    _meta={'fetchedAt':clock[0].isoformat(),'remoteCalls':1})
    async def evidence(*args):return {}
    async def session(d):return {'state':'open'}
    async def calendar():return [DAY]
    service=ms.MarketSnapshots(ms.SnapshotStore(tmp_path),request=request,clock=lambda:clock[0],
                               evidence=evidence,session=session,enqueue=lambda *_:{})
    service.opening_budget=lambda _:dict(available=4)
    jobs=SnapshotJobs(tmp_path,service.collect,clock=lambda:clock[0])
    await jobs.run_intraday('capital-flow',calendar)
    entry=windows.read_latest(tmp_path,DAY)['capital-flow']
    assert entry['attempt_at']==at('09:31:04').isoformat()
    assert 'flow_sector_map' in entry['retry_sources']
    first=len(calls)
    # Same minute: no double-fire, and no TypeError.
    clock[0]=at('09:31:40')
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==first
    # 09:32 opening round: no TypeError, the budget rotation advances one source.
    clock[0]=at('09:32:04')
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)>first
    # Same minute again: paced, no double-fire.
    again=len(calls)
    clock[0]=at('09:32:40')
    await jobs.run_intraday('capital-flow',calendar)
    assert len(calls)==again
    # A clean mood panel with a prior attempt in the same opening window paces
    # one round per minute; the next minute advances without crashing.
    windows.update_latest(tmp_path,DAY,'mood-snapshot',
                          dict(attempt_at=at('09:31:04').isoformat(),retry_sources=[]))
    before=len(calls)
    clock[0]=at('09:31:40')
    await jobs.run_intraday('mood-snapshot',calendar)
    assert len(calls)==before
    clock[0]=at('09:32:04')
    await jobs.run_intraday('mood-snapshot',calendar)
    assert len(calls)>before
