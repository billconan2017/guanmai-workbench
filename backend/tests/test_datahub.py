"""Exact local reads and cross-process history queue behavior in a disposable PostgreSQL."""
import asyncio
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from time import monotonic

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.chart_feed.market_snapshots import Snapshot, SnapshotStore
from app.datahub import backfill, service

DAY = '2026-12-08'
STAMP = DAY+'T18:40:00+08:00'


@pytest.fixture(autouse=True)
def _no_live_daily_import(monkeypatch):
    """The shared daily-import flock lives outside the disposable database.
    A real nightly backfill on this machine must not flip run_once to busy
    or stall queue tests while the suite runs."""
    monkeypatch.setattr(backfill,'daily_history_active',lambda:False)


@pytest.fixture(scope='module')
def postgres(tmp_path_factory):
    if os.geteuid()==0 or not shutil.which('pg_config'):
        pytest.skip('temporary PostgreSQL needs non-root and server binaries')
    bin_dir = Path(subprocess.check_output(['pg_config','--bindir'],text=True).strip())
    if not (bin_dir/'initdb').is_file():
        pytest.skip('PostgreSQL server binaries not installed')
    root = tmp_path_factory.mktemp('datahub')
    data = str(root/'pg')
    subprocess.run([bin_dir/'initdb','-D',data,'-A','trust','--no-sync'],check=True,capture_output=True)
    subprocess.run([bin_dir/'pg_ctl','-D',data,'-o',f"-k {root} -c listen_addresses='' -c fsync=off",
                    '-l',str(root/'pg.log'),'-w','start'],check=True,capture_output=True)
    try:
        yield str(root)
    finally:
        subprocess.run([bin_dir/'pg_ctl','-D',data,'-m','smart','-w','stop'],check=True,capture_output=True)


def install(conn):
    conn.execute(text("DROP VIEW IF EXISTS v_minute_ok"))
    conn.execute(text("DROP TABLE IF EXISTS data_gaps,wb_market_minute,wb_evidence"))
    path = Path(__file__).resolve().parents[1]/'alembic/versions/20261210_market_minute.py'
    spec = importlib.util.spec_from_file_location('market_minute_migration',path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()
    # 生产库还跑了 provenance 迁移（repeat/backfill 约束）；夹具必须同约束，
    # 否则公开补洞腿（source_at = minute+1min）会撞基础迁移的 CHECK。
    prov_path = Path(__file__).resolve().parents[1]/'alembic/versions/20261210_minute_provenance.py'
    prov_spec = importlib.util.spec_from_file_location('minute_provenance_migration',prov_path)
    prov = importlib.util.module_from_spec(prov_spec)
    prov_spec.loader.exec_module(prov)
    with Operations.context(MigrationContext.configure(conn)):
        prov.upgrade()
    conn.execute(text("CREATE VIEW v_minute_ok AS SELECT * FROM wb_market_minute WHERE quality='ok'"))
    conn.execute(text("""CREATE TABLE wb_evidence(api text,trade_date varchar(10),payload jsonb,
        fetched_at timestamptz DEFAULT now(),status text,PRIMARY KEY(api,trade_date))"""))


@pytest.fixture
async def hub(postgres,tmp_path,monkeypatch):
    db = create_async_engine('postgresql+asyncpg:///postgres',connect_args={'host':postgres})
    async with db.begin() as conn:
        await conn.run_sync(install)
    monkeypatch.setattr(service,'engine',db)
    monkeypatch.setattr(service,'snapshot_store',SnapshotStore(tmp_path/'snapshots'))
    monkeypatch.setenv('GUANMAI_DATAHUB_CACHE_ROOT',str(tmp_path/'cache'))
    try:
        yield db
    finally:
        await db.dispose()


def test_params_exact_and_dated():
    a=service.resource('market_tick_history',DAY,{'ts_code':'000555.SZ'})
    assert a.key==service.resource(a.name,DAY,{'trade_date':'20261208','ts_code':'000555'}).key
    with pytest.raises(ValueError):
        service.resource('stockpool_strong',DAY,{'trade_date':'2026-12-07'})
    with pytest.raises(ValueError):
        service.resource('kline_vip_history',DAY,{'full_code':'000555','et':'20261209'})
    with pytest.raises(ValueError):
        service.resource('lhb_daily',DAY,{'token':'secret'})
    with pytest.raises(ValueError):
        service.resource('unknown',DAY,{})
    assert service.verified(a,[{'d':'20261207','t':'09:30:01','p':100}],STAMP) is None
    assert service.verified(a,[{'d':'20261208','t':'09:30:01','p':100}],STAMP)
    r=service.resource('kline_vip_history',DAY,dict(full_code='000555.SZ',interval='1',cq='n',
        st='20261208093000',et='20261208100000'))
    base=dict(o=1,h=2,l=1,c=2,v=1,a=3)
    payload=[dict(base,t=DAY+' 10:01:00'),dict(base,t=DAY+' 10:00:00')]
    assert service.verified(r,payload,STAMP)==[payload[-1]]


async def test_archive_before_cache_deny_and_deduplicate(hub,monkeypatch):
    calls=[]
    async def fail_if_called(*a,**kw):
        calls.append(a)
        raise AssertionError('ordinary reads invoked the gateway')
    monkeypatch.setattr(backfill,'_single_attempt',fail_if_called)
    day='2026-12-04'
    lot=dict(t=DAY+'15:39:57',mc='医药',net3=123)
    service.snapshot_store.write('capital-flow',DAY,Snapshot(STAMP,{'day':DAY},{'flow_sector_map':([lot],STAMP)}))
    r=service.resource('flow_sector_map',DAY,{})
    service.write_cache(r,[dict(lot,net3=999)])
    found=await service.get(r.name,day=DAY)
    assert found['data']==[lot] and found['source']=='warehouse'
    gaps=await asyncio.gather(*(service.get(r.name,day=day) for _ in range(16)))
    assert all(g['status']=='missing' and not g['backfillable'] and g['available_from']==DAY for g in gaps)
    assert (await service.get(r.name,day=day,refresh=True))['status']=='missing'
    assert (await backfill.run_once())['status']=='idle'
    async with hub.connect() as conn:
        assert await conn.scalar(text('SELECT count(*) FROM data_gaps'))==1
    assert calls==[]


async def test_not_ready_on_invalid_data_exponential_retry_and_no_reader_retries(hub,monkeypatch):
    calls=[]
    async def provide(api,params):
        calls.append((api,params))
        return {'ok':True,'data':[{'endDate':'2026-12-07','thsCode':'000555.SZ'}]}
    monkeypatch.setattr(backfill,'_single_attempt',provide)
    assert (await service.get('lhb_daily',day=DAY))['status']=='missing'
    assert calls==[]
    assert (await backfill.run_once())['status']=='retry'
    assert (await backfill.run_once())['status']=='idle'
    assert len(calls)==1
    for _ in range(2):
        assert (await service.get('lhb_daily',day=DAY))['status']=='missing'
    async with hub.begin() as conn:
        delay=await conn.scalar(text("SELECT extract(epoch from next_retry-last_try) FROM data_gaps"))
        assert 300<=delay<302
        await conn.execute(text("UPDATE data_gaps SET next_retry=now(),last_try=now()-interval '300 seconds'"))
    assert (await backfill.run_once())['status']=='retry'
    async with hub.connect() as conn:
        delay=await conn.scalar(text("SELECT extract(epoch from next_retry-last_try) FROM data_gaps"))
        assert 600<=delay<602
    assert len(calls)==2


async def test_queue_keeps_single_consumer_without_serializing_direct_import(hub,monkeypatch):
    active=0
    peak=0
    begins=[]
    first=asyncio.Event()
    overlap=asyncio.Event()
    async def gateway(api,params,*,timeout,on_attempt):
        nonlocal active,peak
        on_attempt()
        begins.append(monotonic())
        active+=1
        peak=max(peak,active)
        first.set()
        if active==2:
            overlap.set()
        await asyncio.wait_for(overlap.wait(),2)
        active-=1
        return {'ok':True,'data':[{'endDate':DAY,'thsCode':'000555.SZ'}]}
    monkeypatch.setattr(backfill.liangmai,'chart_request',gateway)
    await service.get('lhb_daily',day=DAY)
    job=asyncio.create_task(backfill.run_once())
    await first.wait()
    assert (await backfill.run_once())['status']=='busy'
    direct=await backfill.fetch_history('lhb_daily',{'date':DAY})
    assert direct['ok'] and (await job)['status']=='ready'
    assert peak==2 and len(begins)==2
    for _ in range(2):
        result=await service.get('lhb_daily',day=DAY)
        assert result['source']=='cache' and result['data'][0]['endDate']==DAY
    assert (await backfill.run_once())['status']=='idle'
    async with hub.connect() as conn:
        assert await conn.scalar(text('SELECT count(*) FROM data_gaps'))==0
    for api in service.ARCHIVE_ONLY:
        with pytest.raises(ValueError):
            await backfill.fetch_history(api,{})


async def test_missing_bars_backoff_and_retry_staged_publication_without_double_fetch(hub,monkeypatch):
    params=dict(full_code='000555.SZ',interval='1',st='20261208093000',et='20261208150000')
    row=dict(t=DAY+' 09:31:00',o=2,h=3,l=2,c=2)
    fetched=[]
    failures=[service.IncompleteHistory(),OSError()]
    async def gateway(api,wire):
        fetched.append(wire)
        return {'ok':True,'data':[row]}
    async def publish(r,rows):
        assert rows==[row]
        if failures:
            raise failures.pop(0)
    monkeypatch.setattr(backfill,'_single_attempt',gateway)
    monkeypatch.setattr(backfill,'_publish',publish)
    assert (await service.get('kline_vip_history',day=DAY,**params))['status']=='missing'
    assert (await backfill.run_once())['status']=='partial'
    out=await service.get('kline_vip_history',day=DAY,**params)
    assert out['status']=='partial' and out['data']==[row] and out['next_retry']
    async def eligible():
        async with hub.begin() as conn:
            await conn.execute(text('UPDATE data_gaps SET next_retry=now()'))
    await eligible()
    assert (await backfill.run_once())['status']=='retry'
    assert len(fetched)==2
    await eligible()
    assert (await backfill.run_once())['status']=='ready'
    assert len(fetched)==2
    assert (await service.get('kline_vip_history',day=DAY,**params))['data']==[row]
    assert (await backfill.run_once())['status']=='idle'
