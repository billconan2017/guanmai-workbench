"""End-to-end local charts, bounded exact repairs and immutable analytical reads."""
import asyncio
from datetime import date, datetime, timedelta
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import text

from app.chart_feed import local_minutes, period_cache
from app.chart_feed.market_snapshots import Snapshot, SnapshotStore
from app.chart_feed.models import BarBatch
from app.chart_feed.store import ParquetStore
from app.datahub import backfill, parquet_query, service
from app.services import hour_chart,period_sources as chain
from app.services.data_evidence import SH
from test_datahub import hub,postgres

DAY='2026-12-08'
CODE='600198'
CLOSE=datetime.fromisoformat(DAY+'T15:00:01+08:00')


@pytest.fixture(autouse=True)
def _no_live_daily_import(monkeypatch):
    """A real nightly backfill holds the shared daily-import flock outside
    this disposable database; it must not flip run_once to busy in tests."""
    monkeypatch.setattr(backfill,'daily_history_active',lambda:False)


def bar(hm,price=10):
    return dict(t=DAY+' '+hm+':00',o=price,h=price,l=price,c=price,v=4,a=40,pc=10)


def tick(hm,price):
    stamp=datetime.fromisoformat(DAY+'T'+hm+':00+08:00')
    return dict(code=CODE,trade_date=date.fromisoformat(DAY),minute=stamp,source_at=stamp,observed_at=CLOSE,
                open=price,high=price,low=price,close=price,quality='verified',order_exact=True,
                volume_shares=100,amount_yuan=price*100)


def test_ticks_closing_print_joins_last_bucket_and_never_uses_bad_close(tmp_path):
    rows=[tick('14:'+str(i),10) for i in range(55,60)]+[tick('15:00',11)]
    item=chain.historical_fives(CODE,DAY,rows,CLOSE)[DAY+' 15:00:00']
    assert (item['c'],item['v'],item['volume_basis'])==(11,6,'native_lots')
    assert not chain.historical_fives('000555',DAY,rows,CLOSE)
    assert not chain.historical_fives(CODE,DAY,rows,CLOSE-timedelta(seconds=5))
    rows[-1]['order_exact']=False
    assert not chain.historical_fives(CODE,DAY,rows,CLOSE)


async def test_full_hour_session_grid_sources_and_gappy_inputs(monkeypatch,tmp_path):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    async def calendar(*_):
        return 'open',[DAY],None
    async def archives(_code,days,freq):
        return [bar('10:30',20)] if freq==60 else []
    async def empty(*_):
        return {}
    async def samples(*_):
        return []
    monkeypatch.setattr(local_minutes,'window',calendar)
    monkeypatch.setattr(local_minutes,'_archive',archives)
    monkeypatch.setattr(local_minutes,'_zip_bars',empty)
    monkeypatch.setattr(chain.minute_bars,'bars5',samples)
    local={r['t']:dict(r,source='本地原生1分钟合成',volume_basis='native_lots',complete=True)
           for hm in hour_chart.FIVE for r in [bar(hm)]}
    monkeypatch.setattr(chain,'local_native_fives',lambda *args:local.copy())
    version=[0]
    async def fingerprint(*args):
        return [version[0],str(args[-1])]
    monkeypatch.setattr(chain,'revision',fingerprint)
    async def resolved(period,at):
        return await chain.resolve(CODE,DAY,period,'latest',at,enqueue=False)
    out=await resolved('5m',CLOSE)
    assert len(out['items'])==48 and out['gaps']['count']==0
    hour=await resolved('1h',CLOSE)
    assert len(hour['items'])==4 and hour['items'][0]['c']==20 and '原生60' in hour['items'][0]['source']
    assert [r['source'] for r in hour['items'][1:]]==['12根5分钟线合成']*3
    four=await resolved('4h',CLOSE)
    assert len(four['items'])==1 and four['items'][0]['source']=='1根原生60分钟＋3根由完整5分钟线合成的小时线'
    intraday=await resolved('1h',CLOSE.replace(hour=10,minute=39))
    assert len(intraday['items'])==1 and len(intraday['session_grid'])==4
    rolling=await resolved('4h',CLOSE.replace(hour=13,minute=49))
    assert rolling['items']==[] and rolling['forming']['complete'] is False
    assert rolling['forming']['asof']==DAY+' 11:30:00' and rolling['forming']['completed_hours']==2
    assert 'display_history' not in rolling and rolling['current_count']==0
    assert rolling['cache']['bars']==rolling['display_count']==rolling['forming_count']==1
    lost=DAY+' 11:00:00'
    local.pop(lost)
    version[0]+=1
    async def sparse(*_):
        return [dict(bar('11:00'),quality='gappy',missing_minutes=['10:56','10:57'],source='wb_market_minute')]
    monkeypatch.setattr(chain.minute_bars,'bars5',sparse)
    partial=await resolved('5m',CLOSE)
    assert lost in partial['gaps']['missing_times'] and partial['status']=='partial'
    hourly=await resolved('1h',CLOSE)
    assert len(hourly['items'])==3 and lost in hourly['gaps']['missing_times']
    assert not (await resolved('4h',CLOSE))['items']


async def test_durable_exact_keys_budget_and_worker_publish(hub,monkeypatch,tmp_path):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    called=[]
    async def gateway(api,params,*,timeout,on_attempt):
        assert api=='kline_history' and params['st']==params['et'] and params['lt']==1
        on_attempt()
        called.append(params['st'])
        hm=datetime.strptime(params['st'],'%Y%m%d%H%M%S').strftime('%H:%M')
        return dict(ok=True,data=[dict(bar(hm),v=4,a=4000)])
    monkeypatch.setattr(backfill.liangmai,'chart_request',gateway)
    missing=[DAY+' '+s+':00' for s in ('09:55','10:10','10:20')]
    await asyncio.gather(*(chain.register_repairs(CODE,DAY,missing) for _ in range(6)))
    async with hub.connect() as db:
        assert await db.scalar(text('SELECT count(*) FROM data_gaps'))==2
    assert called==[]
    for _ in range(2):
        assert (await backfill.run_once())['status']=='ready'
    assert called==['20261208095500','20261208101000']
    assert (await backfill.run_once())['status']=='idle'
    await chain.register_repairs(CODE,DAY,[missing[2]])
    assert (await backfill.run_once())['status']=='idle'
    assert not await chain.reserve_attempt(dict(full_code=CODE,st='20261208095500'))
    rows=parquet_query.minute_range(CODE,DAY,DAY,frequency='5m')
    assert [r['time'] for r in rows]==missing[:2]
    assert all(r['source']=='kline_history' and r['volume_lots']==4 for r in rows)


async def test_persisted_response_reused_after_process_state_reset_and_invalidated(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    revision={'value':1}
    calls=[]
    async def gen(*_):
        return revision['value']
    async def build(code,day,now):
        calls.append((code,day))
        return dict(code=code,items=[dict(bar('10:30'),source='测试本地来源')],status='ready',
                    gaps=dict(missing_times=[],missing_days=[],count=0))
    monkeypatch.setattr(chain,'revision',gen)
    monkeypatch.setattr(chain,'build_fives',build)
    for _ in range(2):
        proc=period_cache.PeriodCache(clock=lambda:CLOSE)
        out=await proc.resolve(CODE,DAY,'5m','n',local_only=True)
        await proc.close()
        assert out['items'][0]['source']=='测试本地来源'
    assert len(calls)==1
    f=tmp_path/'chart_period'/CODE/'5m'/(DAY+'.json')
    assert json.loads(f.read_text())['source']=='local'
    revision['value']+=1
    await chain.resolve(CODE,DAY,'5m','latest',CLOSE,enqueue=False)
    await chain.resolve('000555',DAY,'5m','latest',CLOSE,enqueue=False)
    assert len(calls)==3


def test_duckdb_daily_snapshots_and_symbol_filter(tmp_path):
    d=ParquetStore(tmp_path/'bars')
    for code in (CODE,'000555'):
        row=dict(code=code,date=DAY,frequency='1d',time=DAY+' 15:00:00',source='native',
                 open=10,high=11,low=10,close=11)
        d.upsert(BarBatch(code,'1d',[row],dict(observed_at=CLOSE.isoformat(),warnings=[])))
    assert [r['code'] for r in parquet_query.daily_range(CODE,DAY,DAY,root=d.root)]==[CODE]
    assert d.read_daily(CODE,DAY,DAY).rows[0]['source']=='native'
    snaps=SnapshotStore(tmp_path/'snaps')
    snaps.write('lhb-daily',DAY,Snapshot(CLOSE.isoformat(),{'day':DAY},{'lhb_daily':([{'endDate':DAY}],CLOSE.isoformat())}))
    assert parquet_query.snapshot_range('lhb-daily',DAY,DAY,root=snaps.root)[0]['day']==DAY
    assert snaps.read('lhb-daily',DAY).sources['lhb_daily'][0][0]['endDate']==DAY


async def test_previous_complete_is_only_for_display_and_never_requests_repairs(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_PERIOD_JSON_ROOT',str(tmp_path))
    previous='2026-12-07'
    async def calendar(*_):
        return 'open',[previous,DAY],None
    calls=[]
    async def session(code,day,period,view,now,*,enqueue):
        calls.append((day,enqueue))
        old=[dict(bar(hm),t=day+' '+hm+':00',complete=True)
             for hm in (hour_chart.SIXTY if period=='1h' else ['15:00'])] if day==previous else []
        return dict(items=old,trade_days=[day],status='ready' if old else 'missing',expected_count=1,
                    gaps=local_minutes._gaps([] if old else [day+' 10:25:00']))
    monkeypatch.setattr(chain,'_session',session)
    monkeypatch.setattr(local_minutes,'window',calendar)
    for period,count in [('1h',4),('4h',1)]:
        actual=await chain.resolve(CODE,DAY,period,'latest',CLOSE,enqueue=True)
        assert actual['items']==[] and actual['current_count']==0 and actual['status']=='partial'
        assert actual['gaps']['missing_days']==[DAY]
        prior=actual['display_history']
        assert prior['day']==previous and len(prior['items'])==count and prior['display_only'] is True
    assert calls==[(DAY,True),(previous,False)]*2


async def test_warehouse_sources_and_sample_evidence_for_larger_candles(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    async def empty(*_):return []
    async def zipped(*_):return {}
    monkeypatch.setattr(local_minutes,'_archive',empty)
    monkeypatch.setattr(local_minutes,'_zip_bars',zipped)
    store=ParquetStore()
    for hm,api in [('09:35','历史逐笔分钟合成'),('09:40','kline_history')]:
        row=dict(code=CODE,date=DAY,frequency='5m',time=DAY+' '+hm+':00',source=api,
                 open=10,high=11,low=10,close=11,volume_lots=4,amount_yuan=4400)
        store.upsert(BarBatch(CODE,'5m',[row],dict(observed_at=CLOSE.isoformat())))
    samples={r['t']:dict(r,quality='ok',complete=True,source='wb_market_minute',v=40,
                         volume_basis='sampled_counter',missing_minutes=[]) for hm in hour_chart.HOURS[0] for r in [bar(hm)]}
    out=await local_minutes._bars_body(CODE,[DAY],5,CLOSE.replace(hour=10,minute=30),local_five=samples)
    first,second=out['items'][:2]
    assert first['source']=='历史逐笔分钟合成' and first['v']==4
    assert second['source']=='量脉原生5分钟' and second['source_api']=='kline_history'
    out['session_grid']=[]
    assert len((await chain.from_fives(CODE,out))['items'])==1
    weak=out['items'][2]
    for fields in [dict(a=None),dict(v=None),dict(quality='gappy'),dict(missing_minutes=['09:41'])]:
        changed={**out,'items':[{**r,**fields} if r['t']==weak['t'] else r for r in out['items']]}
        higher=await chain.from_fives(CODE,changed)
        assert higher['items']==[] and weak['t'] in higher['gaps']['missing_times']


async def test_slow_archive_context_finishes_outside_the_read_and_is_reused(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_PERIOD_JSON_ROOT',str(tmp_path))
    started=asyncio.Event()
    allow=asyncio.Event()
    completed=asyncio.Event()
    calls=[]
    async def slow(*args):
        calls.append(args[0])
        started.set()
        await allow.wait()
        completed.set()
        return dict(day='2026-12-07',display_only=True,status='partial',items=[])
    monkeypatch.setattr(chain,'_previous_complete',slow)
    args=CODE,DAY,'1h','latest',CLOSE
    try:
        assert await asyncio.wait_for(chain._display_context(*args),timeout=.15)==(False,None)
        assert started.is_set()
        assert await chain._display_context(*args)==(False,None)
        allow.set()
        await asyncio.wait_for(completed.wait(),timeout=.15)
        done,result=await chain._display_context(*args)
        assert done and result['day']=='2026-12-07' and calls==[CODE]
    finally:
        allow.set()


HOUR_DAYS=['2026-12-04','2026-12-07',DAY]


async def _hour_chain(monkeypatch,tmp_path,days=HOUR_DAYS,state='open'):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    async def calendar(requested,size):
        assert size in (1,chain.HOUR_SESSIONS)
        if size==1:
            return state,[requested] if requested in days else [],None
        return state,list(days),None
    async def archives(code,days,freq):
        return [dict(t=d+' 10:30:00',o=20,h=20,l=20,c=20,v=4,a=40,pc=10) for d in days] if freq==60 else []
    async def empty(*_):
        return {}
    async def samples(*_):
        return []
    monkeypatch.setattr(local_minutes,'window',calendar)
    monkeypatch.setattr(local_minutes,'_archive',archives)
    monkeypatch.setattr(local_minutes,'_zip_bars',empty)
    monkeypatch.setattr(local_minutes,'_cached_native',lambda *args:{})
    monkeypatch.setattr(chain.minute_bars,'bars5',samples)
    version=[0]
    async def fingerprint(*args):
        return [version[0],str(args[-1])]
    monkeypatch.setattr(chain,'revision',fingerprint)
    def native_fives(code,day,end):
        return {day+' '+hm+':00':dict(t=day+' '+hm+':00',o=10,h=10,l=10,c=10,v=4,a=40,pc=10,
                source='本地原生1分钟合成',volume_basis='native_lots',complete=True) for hm in hour_chart.FIVE}
    monkeypatch.setattr(chain,'local_native_fives',native_fives)
    return version


async def test_hour_window_renders_full_session_window_and_requested_day_counts(monkeypatch,tmp_path):
    await _hour_chain(monkeypatch,tmp_path)
    hour=await chain.resolve(CODE,DAY,'1h','latest',CLOSE,enqueue=False)
    assert hour['trade_days']==HOUR_DAYS and len(hour['items'])==12
    assert [r['t'][:10] for r in hour['items']]==[d for d in HOUR_DAYS for _ in range(4)]
    assert hour['current_count']==4 and hour['status']=='ready'
    assert all(r['c']==20 and '原生60' in r['source'] for r in hour['items'] if r['t'][11:16]=='10:30')
    four=await chain.resolve(CODE,DAY,'4h','latest',CLOSE,enqueue=False)
    assert len(four['items'])==3 and four['current_count']==1
    assert four['forming_count']==0 and four['display_count']==1
    assert all('原生60分钟' in r['source'] for r in four['items'])
    # The renderer receives the whole window; display_history stays a same-day fallback only.
    assert 'display_history' not in hour and 'display_history' not in four


async def test_hour_window_intraday_keeps_prior_days_plus_today_forming(monkeypatch,tmp_path):
    await _hour_chain(monkeypatch,tmp_path)
    at=CLOSE.replace(hour=10,minute=39)
    hour=await chain.resolve(CODE,DAY,'1h','latest',at,enqueue=False)
    assert hour['current_count']==1 and len(hour['items'])==9
    assert hour['items'][-1]['t']==DAY+' 10:30:00' and len(hour['session_grid'])==4
    rolling=await chain.resolve(CODE,DAY,'4h','latest',CLOSE.replace(hour=13,minute=49),enqueue=False)
    assert rolling['current_count']==0 and len(rolling['items'])==2
    assert rolling['forming']['complete'] is False and rolling['forming']['asof']==DAY+' 11:30:00'
    assert rolling['forming_count']==1 and rolling['display_count']==1


async def test_hour_window_closed_requested_day_keeps_window_items(monkeypatch,tmp_path):
    await _hour_chain(monkeypatch,tmp_path,days=['2026-12-04','2026-12-07'],state='closed')
    hour=await chain.resolve(CODE,'2026-12-06','1h','latest',CLOSE,enqueue=False)
    assert hour['requested_session']=='closed' and hour['through_day']=='2026-12-07'
    assert len(hour['items'])==8 and hour['current_count']==0
    assert hour['cache']['hit'] and hour['cache']['bars']==8


async def test_hour_window_gappy_today_never_forges_hours_but_prior_days_stay(monkeypatch,tmp_path):
    version=await _hour_chain(monkeypatch,tmp_path)
    original=chain.local_native_fives
    def sparse(code,day,end):
        rows=original(code,day,end)
        if day==DAY:
            rows.pop(DAY+' 11:00:00')
        return rows
    monkeypatch.setattr(chain,'local_native_fives',sparse)
    version[0]+=1
    hour=await chain.resolve(CODE,DAY,'1h','latest',CLOSE,enqueue=False)
    assert hour['current_count']==3 and len(hour['items'])==11
    assert DAY+' 11:30:00' in hour['missing_times'] and hour['status']=='partial'
    four=await chain.resolve(CODE,DAY,'4h','latest',CLOSE,enqueue=False)
    assert four['current_count']==0 and len(four['items'])==2 and four['status']=='partial'
    assert DAY+' 15:00:00' in four['missing_times']


async def test_multi_day_repairs_keep_per_day_budget(monkeypatch,tmp_path):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    calls=[]
    async def get(name,**params):
        calls.append((params['day'],params['st']))
        return dict(status='queued')
    import app.datahub.service as datahub
    monkeypatch.setattr(datahub,'get',get)
    times=[d+' '+hm+':00' for d in HOUR_DAYS for hm in ('09:55','10:10','10:20')]
    await chain.register_repairs(CODE,DAY,times,days=HOUR_DAYS)
    # Two exact windows per session, never one day's budget spent on another.
    assert calls==[(d,d.replace('-','')+hm.replace(':','')+'00') for d in HOUR_DAYS for hm in ('09:55','10:10')]
    # Without the explicit window only the requested day is eligible, even for
    # brand-new holes that no earlier registration could have masked.
    calls.clear()
    other='2026-12-03'
    fresh=[other+' 10:45:00',DAY+' 10:45:00']
    await chain.register_repairs('600000',other,fresh)
    assert calls==[(other,other.replace('-','')+'104500')]
