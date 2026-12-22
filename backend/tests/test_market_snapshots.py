import asyncio
from collections import Counter
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from app.chart_feed import market_snapshots
from app.services.market_panels import PANEL_SOURCES
from app.chart_feed.market_snapshots import MarketSnapshots, SnapshotStore
from app.services.data_evidence import SH
from app.routers.workbench import router

DAY = '2026-12-08'
NOW = datetime(2026,12,9,12,tzinfo=SH)
SAMPLE = {
    'lhb_daily':[{'thsCode':'000001','name':'测试股份','endDate':DAY,'reason':'价格涨幅偏离',
                  'buyAmount':6100000,'sellAmount':4000000,'topAmount':2100000}],
    'lhb_branch_stat':[{'t':DAY,'yybmc':'营业部甲','totalb':610,'totals':400}],
    'lhb_trader_records':[{'rq':DAY,'gpdm':'000001','yyb':'营业部甲','sblx':'1','mrje':300000,'mcje':50000}],
    'lhb_stock_stat':[{'dm':'000001','mc':'测试股份','count':2,'totalb':610,'totals':400,'netp':210,
                       'xb':1,'xs':1,'t':DAY}],
    'lhb_institution_track':[{'dm':'000001','mc':'测试股份','be':500,'bcount':1,'se':300,'scount':1,
                              'ende':200,'t':DAY}],
    'lhb_institution_detail':[{'dm':'000001','mc':'测试股份','t':DAY,'buy':500,'sell':0,'type':0}],
    'flow_sector_map':[{'t':DAY+'15:40:00','mc':'样本概念','dm':'BK1000','ac3':3,'net3':1000000}],
    'flow_csrc_industry':[{'t':DAY+'15:40:00','mc':'样本行业','dm':'BK1100','ac3':2,'net3':330000}],
    'flow_main_inflow_rank':[{'t':DAY+'16:10:00','dm':'000001','mc':'测试股份','zljlr':11000000}],
    'auction_morning_sector_pro':[{'date':DAY,'bkCode':'880001','bkName':'样本行业','jjzf':'2.2','szjs':3,'xdjs':1}],
    'auction_morning_grab_amount':[{'time':DAY,'period':0,'type':1,'code':'000001','name':'测试股份','qccje':750000}],
    'auction_morning_grab_change':[{'time':DAY,'period':0,'type':4,'code':'000001','name':'测试股份','qczf':2.5}],
    'auction_morning_grab_turnover':[{'time':DAY,'period':0,'type':2,'code':'000001','name':'测试股份',
                                      'qccje':750000,'qczf':2.5}],
    'auction_morning_grab_open':[{'time':DAY,'period':0,'type':3,'code':'000001','name':'测试股份',
                                  'openAmt':1200000,'qczf':2.5}],
    # Tail (period 1) rankings are published after the 15:10 close cross.
    'auction_tail_grab_amount':[{'time':DAY,'period':1,'type':1,'code':'000001','name':'测试股份','qcwtje':900000}],
    'auction_tail_grab_turnover':[{'time':DAY,'period':1,'type':2,'code':'000001','name':'测试股份','qccje':800000}],
    'auction_tail_grab_close':[{'time':DAY,'period':1,'type':3,'code':'000001','name':'测试股份','qczf':1.1}],
    'auction_tail_grab_change':[{'time':DAY,'period':1,'type':4,'code':'000001','name':'测试股份','qczf':1.1}],
    'auction_one_word_limit':{'todayList': [],'dtCount':0,'zt1Count':0,'zt2Count':0},
    'anomaly_emotion_cycle':[{'date1':'20261208','dmqx':5,'szbl':67,'ztjs':40}],
    'stockpool_limit_up':[{'dm':'000001','mc':'测试股份','zf':10,'p':30}],
    'stockpool_broken_board':[{'dm':'000002','mc':'样本股份','zf':7,'p':15}],
    'stockpool_strong':[{'dm':'000003','mc':'样本科技','zf':6,'p':19}],
    'stockpool_limit_down':[{'dm':'000004','mc':'样本跌停','zf':-10,'p':8,'lbt':'134751','fba':5000000}],
    'flow_main_consecutive':[{'t':DAY+'15:36:00','dm':'000001','mc':'测试股份','ts':4,'jdjlr':5000000,
                              'jdjlrl':8.5,'zljlr':3000000,'zxj':12.5,'jdzdf':6.2,'jdhsl':12}],
    'flow_stock_stage_overview':[{'t':DAY+'15:36:00','dm':'000001','mc':'测试股份','jlrl3':6.1,'jlrl5':4.2,
                                  'jlrl10':3.3,'jlrl20':2.2,'jlrl60':1.1,'zxj':12.5,'zdf':3.1,'hsl':8}],
    'flow_net_inflow_rank':[{'t':DAY+'15:36:00','dm':'000001','mc':'测试股份','jlr':6000000,'jlrl':9,
                             'lrzj':20000000,'lczj':14000000,'cje':80000000,'zxj':12.5,'zdf':3.1,'hsl':8}],
    'monitor_new_high':[{'t':DAY,'dm':'sh600001','mc':'创新高','c':15.2,'h':15.5,'l':14,'zdf':6.5,'hs':9,
                         'zdf5':12,'zdf10':18,'zdf20':25}],
    'monitor_new_low':[{'t':DAY,'dm':'bj920186','mc':'创新低','c':8.1,'h':9,'l':8,'zdf':-7.2,'hs':5}],
    'monitor_turnover_surge':[{'t':DAY,'dm':'sz000002','mc':'放量股','c':22,'zdf':4.4,'hs':15,
                               'v':2000000,'pv':500000,'zjl':1500000,'zjf':4}],
    'monitor_volume_surge_days':[{'t':DAY,'dm':'sh600003','mc':'连放量','c':9.9,'zdf':2.2,'hs':11,
                                  'flday':3,'pzdf':14,'phs':30}],
    'monitor_rise_days':[{'t':DAY,'dm':'sh600004','mc':'连涨股','c':30,'zdf':3.3,'hs':6,'szday':5,'pzdf':18}],
    'monitor_fall_days':[{'t':DAY,'dm':'sz000005','mc':'连跌股','c':5.5,'zdf':-2.1,'hs':4,'szday':3,'pzdf':-9}],
}


class Gateway:
    def __init__(self):
        self.calls = Counter()
        self.omit = set()
        self.offline = False
        self.stamp = NOW

    async def __call__(self,api,params):
        self.calls[api] += 1
        await asyncio.sleep(.005)
        if self.offline or api in self.omit:
            return {'ok':False,'code':'network_error'}
        return {'ok':True,'data':SAMPLE[api], '_meta':{'fetchedAt': self.stamp.isoformat()}}


async def empty_evidence(day, apis):
    return {}


async def open_session(day):
    return {'state':'open'}


def setup(tmp_path, gateway, clock=lambda:NOW, *, evidence=empty_evidence, session=open_session, enqueue=None):
    return MarketSnapshots(SnapshotStore(tmp_path),request=gateway,evidence=evidence,clock=clock,
                           session=session,enqueue=enqueue or (lambda *_:{'state':'queued','retry_after':1}))


SPECS = [
    ('lhb-daily', ('items','top_buy','top_sell'), 'lhb_trader_records'),
    ('capital-flow', ('sectors','stocks'), 'flow_main_inflow_rank'),
    ('auction-review', ('sectors','grabs','one_word_limit'), 'auction_morning_sector_pro'),
    ('mood-snapshot', ('emotion','limit_up','broken','strong'), 'anomaly_emotion_cycle'),
    ('intraday-monitor', ('new_extremes','turnover_surge','day_streaks'), 'monitor_new_high')
]


@pytest.mark.parametrize('name,fields,omit',SPECS)
async def test_http_never_waits_then_reads_worker_parquet_after_restart(tmp_path,monkeypatch,name,fields,omit):
    mock = Gateway()
    now = [datetime(2026,12,8,15,35,tzinfo=SH)]
    mock.stamp = now[0]
    queued=[]
    service=setup(tmp_path,mock,lambda:now[0],enqueue=lambda n,d:queued.append((n,d)) or {'state':'queued'})
    monkeypatch.setattr(market_snapshots,'get_panel',service.get)
    app=FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as client:
        uri=f'/api/workbench/{name}?day={DAY}'
        responses=await asyncio.gather(*(client.get(uri) for _ in range(6)))
        first=responses[0].json()
        assert all(r.status_code==200 and r.json()==first for r in responses)
        assert first['status']=='missing' and first['reason'] and 'available_from' in first
        assert first['not_backfillable']==(name in ('capital-flow','intraday-monitor'))
        assert bool(queued)==(name not in ('capital-flow','intraday-monitor')) and not mock.calls
        assert not service.store.path(name,DAY).exists()
        await asyncio.gather(*(service.collect(name,DAY,daily=True) for _ in range(6)))
        assert mock.calls and max(mock.calls.values())==1
        assert (tmp_path/DAY/(name+'.parquet')).read_bytes()[:4]==b'PAR1'
        now[0]+=timedelta(days=1)
        mock.offline=True
        calls=dict(mock.calls)
        reloaded=setup(tmp_path,mock,lambda:now[0])
        monkeypatch.setattr(market_snapshots,'get_panel',reloaded.get)
        result=(await client.get(uri)).json()
        assert result['day']==DAY and result['updated_at'] and set(fields)<=result.keys()
        assert result['status'] in ('ready','partial') and calls==mock.calls
        if result['status']=='partial':
            assert result['gaps']
        if name=='capital-flow':
            assert 'northbound' not in result
        assert all(x['present'] for x in result['source_availability'].values())


@pytest.mark.parametrize('name,fields,omit',SPECS)
async def test_daily_missing_component_is_partial_once_saved(tmp_path,name,fields,omit):
    mock=Gateway()
    mock.omit={omit}
    mock.stamp=datetime(2026,12,8,15,35,tzinfo=SH)
    service=setup(tmp_path,mock,lambda:mock.stamp)
    result=await service.collect(name,DAY,daily=True)
    assert result['status']=='partial' and result['gaps'] and result['retryable']
    calls=dict(mock.calls)
    loaded=await service.get(name,DAY)
    assert loaded['status']=='partial' and loaded['source_availability'][omit]['present'] is False
    assert mock.calls==calls


async def test_get_only_reads_files_even_when_jobs_block_and_when_panel_is_mixed(tmp_path):
    async def forbidden(*args):
        raise AssertionError('read path unexpectedly left the warehouse')
    queued=[]
    service=setup(tmp_path,forbidden,evidence=forbidden,session=forbidden,
                  enqueue=lambda n,d:queued.append(n) or {'state':'queued'})
    for _ in range(3):
        for name,_,_ in SPECS:
            panel=await asyncio.wait_for(service.get(name,DAY),timeout=.15)
            assert panel['status']=='missing'
            if name in ('capital-flow','intraday-monitor'):
                assert panel['not_backfillable'] and not panel.get('backfill')
            else:
                assert not panel['not_backfillable'] and panel['backfill']['state']=='queued'
            if name=='mood-snapshot':
                sources=panel['source_availability']
                assert sources['anomaly_emotion_cycle']['not_backfillable']
                assert not sources['stockpool_limit_up']['not_backfillable']
    assert 'capital-flow' not in queued and 'intraday-monitor' not in queued


async def test_historical_worker_requests_only_explicit_date_apis_even_with_retries(tmp_path):
    gateway=Gateway()
    service=setup(tmp_path,gateway)
    auction=await service.collect('auction-review',DAY)
    assert auction['sectors'] and not auction['retryable']
    lhb=await service.collect('lhb-daily',DAY)
    assert lhb['items'] and lhb['status']=='partial'
    mood=await service.collect('mood-snapshot',DAY)
    assert mood['limit_up'] and mood['emotion']['value'] is None
    assert not mood['retryable'] and not lhb['retryable']
    await service.collect('capital-flow',DAY)
    assert not set(gateway.calls).intersection(
        ('flow_sector_map','flow_csrc_industry','flow_main_inflow_rank',
         'anomaly_emotion_cycle','lhb_branch_stat'))
    calls=dict(gateway.calls)
    await service.collect('mood-snapshot',DAY)
    assert calls==gateway.calls


async def test_daily_latest_only_sources_can_never_be_requested_at_other_times_or_for_prior_day(tmp_path):
    mock=Gateway()
    now=[datetime(2026,12,8,15,34,tzinfo=SH)]
    service=setup(tmp_path,mock,lambda:now[0])
    assert (await service.collect('capital-flow',DAY,daily=True))['status']=='missing' and not mock.calls
    await service.collect('mood-snapshot',DAY)
    assert 'anomaly_emotion_cycle' not in mock.calls
    now[0]+=timedelta(days=1)
    assert not (await service.collect('capital-flow',DAY,daily=True))['retryable']
    assert not any(api.startswith('flow_') for api in mock.calls)


async def test_wrong_source_day_is_rejected_even_during_daily_capture(tmp_path):
    gateway=Gateway()
    now=datetime(2026,12,8,15,35,tzinfo=SH)
    async def previous(api,params):
        r=await gateway(api,params)
        r['data']=[{**v,'t':'2026-12-07 15:30:00','trade_date':'2026-12-07'} for v in r['data']]
        return r
    service=setup(tmp_path,previous,lambda:now)
    data=await service.collect('capital-flow',DAY,daily=True)
    assert data['status']=='missing' and not data['stocks'] and 'northbound' not in data
    assert not service.store.path('capital-flow',DAY).exists()


async def test_first_sector_capture_is_not_a_prior_stock_only_capture(tmp_path):
    mock=Gateway()
    now=[datetime(2026,12,7,15,35,tzinfo=SH)]
    async def capital(api,params):
        r=await mock(api,params)
        r['_meta']['fetchedAt']=now[0].isoformat()
        if now[0].day==7:
            if api!='flow_main_inflow_rank':
                return {'ok':False}
            r['data']=[{**x,'t':'2026-12-0715:35:00'} for x in r['data']]
        return r
    service=setup(tmp_path,capital,lambda:now[0])
    await service.collect('capital-flow','2026-12-07',daily=True)
    now[0]+=timedelta(days=1)
    await service.collect('capital-flow',DAY,daily=True)
    calls=dict(mock.calls)
    for day in ('2026-12-04','2026-11-27'):
        absent=await service.get('capital-flow',day)
        assert absent['status']=='missing' and absent['not_backfillable'] is True
        assert absent['available_from']==DAY
        assert absent['reason']==f'板块资金自 {DAY} 起开始记录，{day} 无快照'
    stock_only=await service.get('capital-flow','2026-12-07')
    assert stock_only['stocks'] and stock_only['status']=='partial'
    assert DAY in stock_only['source_availability']['flow_sector_map']['reason']
    assert calls==mock.calls


async def test_weekend_holiday_and_unconfirmed_auction_zero_never_report_success(tmp_path):
    mock=Gateway()
    service=setup(tmp_path,mock)
    weekend=await service.get('auction-review','2026-12-06')
    assert weekend['status']=='missing' and '休市' in weekend['reason'] and weekend['not_backfillable']
    async def closed(day):return {'state':'closed'}
    holiday=await setup(tmp_path,mock,session=closed).collect('auction-review','2026-10-01')
    assert holiday['status']=='missing' and not holiday['retryable'] and not mock.calls
    # Every auction source must fail: with any board still answering the panel is
    # legitimately partial, not missing.
    mock.omit=set(PANEL_SOURCES['auction-review'])
    unsupported=await service.collect('auction-review',DAY)
    assert unsupported['status']=='missing' and unsupported['one_word_counts']['zt1Count'] is None
    assert not service.store.path('auction-review',DAY).exists()


async def test_archived_market_time_and_retryable_partial_are_preserved(tmp_path):
    now=datetime(2026,12,8,15,35,tzinfo=SH)
    mock=Gateway()
    async def morning(api,params):
        r=await mock(api,params)
        if api.startswith('flow_'):
            r['data']=[{**v,'t':DAY+'10:42:00'} for v in r['data']]
        return r
    await setup(tmp_path,morning,lambda:now).collect('capital-flow',DAY,daily=True)
    stored=await setup(tmp_path,morning).get('capital-flow',DAY)
    assert stored['status']=='partial' and '10:42 的盘中截面' in str(stored['gaps'])
    mock.omit={'lhb_trader_records'}
    service=setup(tmp_path,mock)
    partial=await service.collect('lhb-daily',DAY)
    assert partial['items'] and partial['retryable']
    before=dict(mock.calls)
    mock.omit.clear()
    restored=await setup(tmp_path,mock,lambda:NOW+timedelta(minutes=5)).collect('lhb-daily',DAY)
    assert restored['items'][0]['buy_seats'] and not restored['retryable']
    assert mock.calls['lhb_daily']==before['lhb_daily']


async def test_northbound_flow_is_removed_from_the_panel_model(tmp_path):
    # 交易所自 2024-08-19 起停止披露北向实时净买入，接口值恒 0 且无日期 → 面板已彻底摘除。
    from app.services.market_panels import PANEL_SOURCES
    assert 'northbound_flow_overview' not in PANEL_SOURCES['capital-flow']
    now=datetime(2026,12,8,15,35,tzinfo=SH)
    service=setup(tmp_path,Gateway(),lambda:now)
    data=await service.collect('capital-flow',DAY,daily=True)
    assert 'northbound' not in data and data['sectors']
    assert all('northbound' not in v for v in data.get('source_availability',{}).values())


async def test_verified_stocks_on_disk_during_slow_seats_and_visible_after_restart(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    gateway = Gateway()
    async def local(day, apis):
        return {'lhb_daily': (SAMPLE['lhb_daily'], datetime(2026,12,8,16,tzinfo=SH))}
    async def slow(api, params):
        assert api=='lhb_trader_records'
        entered.set()
        await release.wait()
        return await gateway(api,params)
    service=setup(tmp_path,slow,evidence=local)
    task=asyncio.create_task(service.collect('lhb-daily',DAY))
    try:
        await asyncio.wait_for(entered.wait(),timeout=2)
        # A separate service reads disk, and can render the actual core without waiting.
        restarted=setup(tmp_path,gateway)
        core=await asyncio.wait_for(restarted.get('lhb-daily',DAY),timeout=.10)
        assert core['status']=='partial' and core['day']==DAY
        assert [row['code'] for row in core['items']]==['000001']
        assert core['pending_sources']==['lhb_trader_records'] and core['backfill']['state']=='queued'
        assert core['updated_at'].startswith(DAY)
        # Simulate restoring a copy of the interim partition in another process.
        import shutil
        recovery=tmp_path/'recovery'
        (recovery/DAY).mkdir(parents=True)
        shutil.copyfile(tmp_path/DAY/'lhb-daily.parquet',recovery/DAY/'lhb-daily.parquet')
        recovered=await setup(recovery,gateway).collect('lhb-daily',DAY)
        assert recovered['items'][0]['buy_seats'] and 'pending_sources' not in recovered
        assert not gateway.calls.get('lhb_daily')
    finally:
        release.set()
        await task
    complete=await service.get('lhb-daily',DAY)
    assert complete['items'][0]['buy_seats'] and 'pending_sources' not in complete and 'backfill' not in complete


async def test_no_core_rows_do_not_publish_empty_interim_partition(tmp_path):
    entered,release=asyncio.Event(),asyncio.Event()
    async def local(day,apis):
        return {'lhb_trader_records': (SAMPLE['lhb_trader_records'],NOW)}
    async def slow(api,params):
        entered.set()
        await release.wait()
        return {'ok':False,'code':'timeout'}
    service=setup(tmp_path,slow,evidence=local)
    task=asyncio.create_task(service.collect('lhb-daily',DAY))
    try:
        await asyncio.wait_for(entered.wait(),timeout=2)
        assert not service.store.path('lhb-daily',DAY).exists()
    finally:
        release.set()
        final=await task
    assert final['status']=='missing' and not service.store.path('lhb-daily',DAY).exists()

async def test_prepare_coverage_warms_every_family_once_before_first_read(tmp_path,monkeypatch):
    service=setup(tmp_path,Gateway())
    monkeypatch.setattr(market_snapshots,'_service',service)
    await market_snapshots.prepare_coverage()
    assert set(service.store._coverage) == {name for name,_,_ in SPECS}
    def forbidden(*args):
        raise AssertionError('a warmed read should not enumerate disk partitions')
    monkeypatch.setattr(type(tmp_path),'glob',forbidden)
    assert (await service.get('capital-flow',DAY))['status']=='missing'


async def test_read_todays_close_job_without_waking_scheduler_or_exposing_another_day(tmp_path):
    from app.chart_feed.snapshot_jobs import SnapshotJobs
    now=datetime(2026,12,8,15,36,tzinfo=SH)
    def forbidden(*args):raise AssertionError('a close status lookup cannot enqueue or collect')
    service=setup(tmp_path,forbidden,lambda:now,enqueue=forbidden)
    assert 'archive_job' not in await service.get('capital-flow',DAY)
    assert not (tmp_path/'_jobs').exists()
    jobs=SnapshotJobs(tmp_path,forbidden,clock=lambda:now)
    marker,statefile=jobs._paths('capital-flow',DAY,True)
    marker.parent.mkdir(parents=True)
    marker.touch()
    queued=await service.get('capital-flow',DAY)
    assert queued['archive_job']=={'state':'queued','attempts':0}
    state={'state':'retrying','attempts':1,'checked_at':now.isoformat(),
           'next_at':now.timestamp()+300, 'last_error':'未取得同日记录'}
    jobs._save(statefile,state)
    status=await service.get('capital-flow',DAY)
    assert status['status']=='missing' and status['not_backfillable']
    assert 'backfill' not in status and status['archive_job']==state
    assert '15:35' not in status['reason']
    assert 'archive_job' not in (await service.get('capital-flow','2026-12-07'))
    history=setup(tmp_path,forbidden,lambda:NOW,enqueue=forbidden)
    assert 'archive_job' not in (await history.get('capital-flow',DAY))


async def test_auction_uses_three_verified_early_receipts_and_only_asks_for_missing_detail(tmp_path):
    now=datetime.fromisoformat(DAY+'T09:36:00+08:00')
    early=datetime.fromisoformat(DAY+'T09:26:03+08:00')
    gateway=Gateway()
    gateway.stamp=now
    criteria=set(SAMPLE).intersection(market_snapshots.PANEL_SOURCES['auction-review'])-{'auction_one_word_limit'}
    async def evidence(day,apis):
        return {api:(SAMPLE[api],early) for api in criteria}
    queued=[]
    svc=setup(tmp_path,gateway,lambda:now,evidence=evidence,enqueue=lambda name,day:queued.append(name))
    result=await svc.collect('auction-review',DAY)
    assert gateway.calls=={'auction_one_word_limit':1}
    assert result['auction_captured_at']==early.isoformat() and len(result['grabs'])==1
    assert result['one_word_counts']['zt1Count']==0
    now+=timedelta(minutes=15)
    assert (await svc.get('auction-review',DAY))['sectors']
    assert queued==[]
    await svc.collect('auction-review',DAY)
    assert gateway.calls=={'auction_one_word_limit':1}


async def test_historical_partial_with_missing_backfillable_sources_queues_fill(tmp_path):
    # A close archive saved before the six new boards existed (or with failed
    # backfillable sources) must be revisited on read, not frozen as partial.
    now=datetime.fromisoformat(DAY+'T15:40:00+08:00')
    gateway=Gateway()
    gateway.stamp=now
    gateway.omit={'auction_morning_grab_open','auction_morning_grab_turnover',*market_snapshots.AUCTION_TAIL}
    svc=setup(tmp_path,gateway,lambda:now)
    saved=await svc.collect('auction-review',DAY,daily=True)
    assert saved['status']=='partial' and not saved['archive_complete']
    later=datetime.fromisoformat('2026-12-09T10:00:00+08:00')
    queued=[]
    reader=setup(tmp_path,gateway,lambda:later,
                 enqueue=lambda n,d:queued.append((n,d)) or {'state':'queued','retry_after':0})
    panel=await reader.get('auction-review',DAY)
    assert panel['status']=='partial'
    assert queued==[('auction-review',DAY)]
    assert panel['backfill']['state']=='queued'


async def test_historical_fill_merges_local_receipts_and_backfills_tail_by_trade_date(tmp_path):
    early=datetime.fromisoformat(DAY+'T09:26:03+08:00')
    morning=datetime.fromisoformat(DAY+'T09:36:00+08:00')
    gateway=Gateway()
    gateway.stamp=morning
    gateway.omit={'auction_morning_grab_open','auction_morning_grab_turnover'}
    criteria={'auction_morning_sector_pro','auction_morning_grab_amount','auction_morning_grab_change'}
    async def early_evidence(day,apis):
        return {api:(SAMPLE[api],early) for api in apis if api in criteria}
    svc=setup(tmp_path,gateway,lambda:morning,evidence=early_evidence)
    await svc.collect('auction-review',DAY)
    # Next day: the two missing morning boards already exist as local receipts,
    # and the tail boards accept an explicit tradeDate backfill.
    later=datetime.fromisoformat('2026-12-09T10:00:00+08:00')
    gateway2=Gateway()
    gateway2.stamp=later
    calls=[]
    async def spy(api,params):
        calls.append((api,dict(params)))
        return await gateway2(api,params)
    async def full_evidence(day,apis):
        out={api:(SAMPLE[api],early) for api in apis if api in criteria}
        for api in ('auction_morning_grab_open','auction_morning_grab_turnover'):
            if api in apis:
                out[api]=(SAMPLE[api],early)
        return out
    queued=[]
    svc2=MarketSnapshots(SnapshotStore(tmp_path),request=spy,evidence=full_evidence,clock=lambda:later,
                         session=open_session,enqueue=lambda n,d:queued.append((n,d)) or {'state':'queued'})
    result=await svc2.collect('auction-review',DAY)
    assert not result['retryable']
    assert {api for api,_ in calls}==set(market_snapshots.AUCTION_TAIL)
    assert all(p.get('tradeDate')==DAY and p.get('period')=='1' for _,p in calls)
    panel=await svc2.get('auction-review',DAY)
    assert all(panel['source_availability'][api]['present']
               for api in market_snapshots.PANEL_SOURCES['auction-review'])
    # A complete historical panel no longer requeues on every read.
    assert queued==[]
