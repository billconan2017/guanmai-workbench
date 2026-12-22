import asyncio
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from app.chart_feed.store import ParquetStore
from app.chart_feed.models import BarBatch
from app.market_hours import time_grid
from scripts import restore_minute_archive as repair

DAY='2026-12-08'
CODE='000062'

def bar(hm,**changes):
    return dict(dict(t=DAY+' '+hm+':00',o=10,h=10,l=10,c=10,v=10,a=10000),**changes)

def test_exact_241_native_rows_and_zero_call_reread(tmp_path):
    calls=[]
    async def fetch(api,p):
        calls.append(p)
        lo,hi=[v[-6:-4]+':'+v[-4:-2] for v in (p['st'],p['et'])]
        minutes=[t for t in time_grid(1) if lo<=t<=hi]
        assert len(minutes)<=p['lt']<=60
        return dict(ok=True,data=[bar(t) for t in minutes],code=0,_meta={'remoteCalls':1})
    store=ParquetStore(tmp_path)
    row=asyncio.run(repair.repair(store,CODE,DAY,1,fetch))
    assert (row['after'],row['last'],row['missing_times'])==(241,'15:00',[])
    assert [p['lt'] for p in calls]==[60,60,60,60,1]
    second=asyncio.run(repair.repair(store,CODE,DAY,1,fetch))
    assert second['attempts']==[] and second['before']==241 and len(calls)==5
    assert row['source_counts']=={'kline_vip_history':241}

def test_wrong_date_symbol_adjustment_duplicates_suspension_and_lunch_are_rejected():
    data=[bar('09:30'),bar('09:30'),bar('09:31'),bar('09:31',a=2400),bar('09:32',dm='000001.SZ'),
          bar('09:33',t='2026-12-09 09:33:00'),bar('09:34',cq='f'),bar('09:35',sf=1),bar('13:00')]
    batch=repair.normalize(data,CODE,DAY,1,'09:30','15:00','kline_vip_history',repair.now())
    assert [r['time'][11:16] for r in batch.rows]==['09:30']
    assert batch.rows[0]['volume_lots']==10 and batch.rows[0]['amount_yuan']==10000

def test_missing_opening_stays_missing_and_only_that_request_retries(tmp_path):
    async def first(api,p):
        lo,hi=[v[-6:-4]+':'+v[-4:-2] for v in (p['st'],p['et'])]
        return dict(ok=True,data=[bar(t) for t in time_grid(1) if lo<=t<=hi and t!='09:30'],code=0,_meta={'remoteCalls':1})
    store=ParquetStore(tmp_path)
    row=asyncio.run(repair.repair(store,CODE,DAY,1,first))
    assert row['after']==240 and row['missing_times']==['09:30'] and not row['complete']
    async def retry(api,p):
        assert p['st']==p['et']=='20261208093000' and p['lt']==1
        return dict(ok=True,data=[bar('09:30')],code=0,_meta={'remoteCalls':1})
    assert asyncio.run(repair.repair(store,CODE,DAY,1,retry))['after']==241

def test_five_minute_repair_single_kline_history_leg_and_only_missing_rows_written(tmp_path):
    # 5分钟只有 kline_history 一条通道（旧 quote_bars_history 不在官方目录里）；
    # lt=60 覆盖整日 48 根，已有行不重写，只补缺失分钟。
    calls=[]
    async def fetch(api,p):
        calls.append((api,p['lt']))
        assert api=='kline_history' and p['lt']==60
        return dict(ok=True,data=[bar(t) for t in time_grid(5) if t!='11:30'],code=0,_meta={'remoteCalls':1})
    store=ParquetStore(tmp_path)
    row=asyncio.run(repair.repair(store,CODE,DAY,5,fetch))
    assert calls==[('kline_history',60)]
    assert row['source_counts']=={'kline_history':47}
    assert row['after']==47 and not row['complete']
    assert row['missing_times']==['11:30']
    assert repair.checked(store,CODE,DAY,5)['09:35']['close']==10
    # 下一轮 pass 只补缺的那一根，已核验的行原样保留
    async def fill(api,p):
        return dict(ok=True,data=[bar('11:30',o=20,h=20,l=20,c=20)],code=0,_meta={'remoteCalls':1})
    second=asyncio.run(repair.repair(store,CODE,DAY,5,fill))
    assert second['after']==48 and second['complete']
    assert repair.checked(store,CODE,DAY,5)['09:35']['close']==10

def test_checkpoint_reuses_verified_partition_and_repairs_removed_file(tmp_path,monkeypatch):
    root=tmp_path/'ledger'
    daycodes={'codes':[CODE]}
    async def scope(days,stage):return {d:daycodes for d in days}
    calls=[]
    native=repair.repair
    async def patch(store,code,d,f):
        async def fetch(api,p):
            lo,hi=[v[-6:-4]+':'+v[-4:-2] for v in (p['st'],p['et'])]
            return dict(ok=True,data=[bar(t) for t in time_grid(1) if lo<=t<=hi],code=0)
        calls.append(code)
        return await native(store,code,d,f,fetch)
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'bars'))
    monkeypatch.setattr(repair,'scope',scope)
    monkeypatch.setattr(repair,'repair',patch)
    lane=asyncio.run(repair.run('pool',[DAY],root))
    assert repair.read(lane/'checkpoint.json')['completed']==1
    asyncio.run(repair.run('pool',[DAY],root))
    assert calls==[CODE]
    ParquetStore()._path(CODE,DAY,'1m').unlink()
    asyncio.run(repair.run('pool',[DAY],root))
    assert calls==[CODE,CODE]

def test_timer_is_retired_only_after_the_last_verified_stock_day(tmp_path,monkeypatch):
    calls=[]
    monkeypatch.setattr(repair.subprocess,'run',lambda argv,check:calls.append(argv))
    ck=tmp_path/'checkpoint.json'
    repair.atomic(ck,dict(tasks_total=3,completed=2,pending=['12-08_000062']))
    assert not repair.retire_if_complete('market5',tmp_path) and not calls
    repair.atomic(ck,dict(tasks_total=3,completed=3,pending=[]))
    assert repair.retire_if_complete('market5',tmp_path)
    assert calls==[['systemctl','--user','disable','--now','guanmai-minute-archive-market5.timer']]
    assert repair.read(tmp_path/'retired.json')['verified']==3

def test_archive_yields_all_opening_permits_including_inflight_headroom():
    from datetime import datetime
    def seconds(text):
        return repair.opening_pause_seconds(datetime.fromisoformat(text+'+08:00'))
    assert seconds('2026-12-11T09:27:59')==0
    assert seconds('2026-12-11T09:28:00')==1920
    assert seconds('2026-12-11T09:30:00')==1800
    assert seconds('2026-12-11T09:59:59')==1
    assert seconds('2026-12-11T10:00:00')==0
    assert seconds('2026-12-12T09:30:00')==0
