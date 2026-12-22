from datetime import datetime, timedelta
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import text

from app.services import quote_calibrate as q
from app.services import market_minute_archive as archive
from app.services.data_evidence import SH


AT=datetime(2026,12,10,10,40,1,tzinfo=SH)
DAY=AT.date()
CODE="600198"


def bar(at=AT,**changes):
    return dict(dict(t=at.replace(second=0).isoformat(),o=10,h=10,l=10,c=10,a=1000000,v=1000,sf=0),**changes)


def test_native_normalizes_actual_end_label_and_rejects_conflicts_unknown_units():
    raw=[bar(AT-timedelta(minutes=i)) for i in range(6)]
    raw.extend([bar(AT+timedelta(minutes=1)),bar(AT,dm="600999.SH"),bar(AT,interval="5"),
                bar(AT,cq="f"),bar(AT-timedelta(minutes=2),c=9,l=9),
                bar(AT-timedelta(minutes=6),a=4700),bar(AT,sf=1)])
    clean=q.normalized_minutes(CODE,raw,"kline_latest",AT,latest_only=False)
    assert len(clean)==6
    assert not any(r["minute"][11:16]=="10:38" for r in clean)
    assert clean[-1]["volume_lots"]==1000 and clean[-1]["amount"]==1000000
    assert clean[0]["volume_lots"] is None and clean[0]["amount"] is None
    assert len(q.normalized_minutes(CODE,raw,"kline_latest",AT))==5


def tick_rows():
    return [{"d":DAY.isoformat(),"t":t,"v":v,"p":10,"ts":s}
            for t,v,s in [("10:37:12",100000,1),("10:38:52",100000,2),("10:39:58",100000,1)]]


def candles():
    return [{"t":DAY.isoformat()+" 10:"+m+":00","amount":1000000,"v":1000} for m in ("38","39","40")]


def test_tick_pulse_verified_floor_minute_and_incremental_units():
    rows=tick_rows()
    pulse=q.pulse(CODE,rows+[dict(rows[0],t="10:40:00")],AT,candles())
    assert (pulse["buy"],pulse["sell"],pulse["net"],pulse["quality"],pulse["trades"])==(2e6,1e6,1e6,"verified",3)
    assert q.pulse(CODE,[dict(r,v=1000) for r in rows],AT,candles())["net"]==1e6
    assert q.pulse(CODE,[dict(r,ts=0) for r in rows],AT,candles())["net"]==0


@pytest.mark.parametrize("case",["truncated","units","side","date","symbol","no corroboration"])
def test_tick_unknown_is_null_not_zero(case):
    rows=tick_rows()
    c=candles()
    if case=="truncated":rows=rows[1:]
    if case=="units":rows[0]["v"]*=10
    if case=="side":rows[0]["ts"]="外"
    if case=="date":rows[0]["d"]="2026-12-09"
    if case=="symbol":rows[0]["ts_code"]="000555.SZ"
    if case=="no corroboration":c=[]
    pulse=q.pulse(CODE,rows,AT,c)
    assert pulse["quality"]=="unverified" and pulse["reason"]
    assert pulse["net"] is pulse["buy"] is pulse["sell"] is None


def test_rotation_and_calendar_bounds(monkeypatch):
    pool=[str(600000+i) for i in range(60)]
    # Only the native-minute lane survives; tick attempts never gate rotation.
    monkeypatch.setattr(q,"attempted",{("tick",c):AT-timedelta(seconds=17) for c in pool[:2]})
    selected=q.plan(pool,pool[:10],AT)
    assert len([x for x in selected if x[0]=="cal"])==20
    assert not [x for x in selected if x[0]=="tick"]
    assert not q.session(AT.replace(hour=12)) and not q.session(AT+timedelta(days=2))
    ds=[(DAY-timedelta(days=i)).isoformat() for i in range(5)]
    assert archive.retention_cutoff(ds,DAY.isoformat(),2).isoformat()=="2026-12-09"


async def test_budget_denial_yields_once_without_touching_other_candidates(monkeypatch):
    now=q.datetime.now(SH)
    # Simulate a trading session so the test also works outside market hours.
    now=AT
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return AT
    monkeypatch.setattr(q,"datetime",Clock)
    async def calendar():return [DAY.isoformat()]
    async def candidates(*args):return ["600198","002536","000555"],["600198"]
    async def seed(*args):pass
    calls=[]
    async def fake(api,params,**kw):
        calls.append((api,params))
        assert kw["priority"]=="calibration"
        return dict(ok=False,code=429,_meta={"remoteCalls":0,"budgetScope":"opening_30m","retryAfterSeconds":10})
    monkeypatch.setattr(q,"attempted",{})
    monkeypatch.setattr(q,"next_remote",None)
    monkeypatch.setattr(q,"stored_calendar",calendar)
    monkeypatch.setattr(q,"candidates",candidates)
    monkeypatch.setattr(q,"seed_local",seed)
    monkeypatch.setattr(q,"restore_partitions",seed)
    async def cal(*args):return {}
    monkeypatch.setattr(q,"read_minutes",cal)
    monkeypatch.setattr(q.liangmai,"chart_request",fake)
    await q.collect(now)
    await q.collect(now)
    assert len(calls)==1 and not q.attempted


@pytest.mark.skipif(os.getenv("FUPAN_TEST_DB")!="1",reason="requires isolated database")
async def test_real_calibrated_versions_keep_raw_asof_and_archive(tmp_path,monkeypatch):
    from app.database import engine
    monkeypatch.setenv("GUANMAI_MARKET_MINUTE_ROOT",str(tmp_path))
    c,n=CODE,"000555"
    at=AT.replace(second=0)
    try:
        assert await q.save_minutes(c,AT,q.normalized_minutes(c,[bar()], "kline_latest",AT))==1
        later=AT+timedelta(seconds=14)
        assert await q.save_minutes(c,later,q.normalized_minutes(c,[bar()], "kline_latest",later))==0
        revised=q.normalized_minutes(c,[bar(c=10.01,h=10.01)],"kline_latest",later)
        assert await q.save_minutes(c,later,revised)==1
        assert (await q.read_minutes([c],DAY,at))[c]==[]
        assert (await q.read_minutes([c],DAY,AT))[c][0]["c"]==10
        assert (await q.read_minutes([c],DAY,later))[c][0]["c"]==10.01
        await q.save_pulse(q.pulse(c,[],AT,[]))
        await q.save_pulse(q.pulse(n,tick_rows(),AT,candles()))
        async with engine.connect() as db:
            assert await db.scalar(text("SELECT count(*) FROM wb_market_minute WHERE code=:code AND trade_date=:d"),{"code":c,"d":DAY})==0
            assert await db.scalar(text("SELECT net FROM wb_tick_pulse WHERE code=:c"),{"c":c}) is None
            assert await db.scalar(text("SELECT net FROM wb_tick_pulse WHERE code=:c"),{"c":n})==1e6
        assert await archive.archive_day(DAY,calibrated=True)==2
        assert (await q.read_minutes([c],DAY,AT))[c][0]["c"]==10
        assert (await q.read_minutes([c],DAY,later))[c][0]["c"]==10.01
        with pytest.raises(ValueError,match="already archived"):
            await q.save_minutes(c,later,revised)
        assert not archive.archive_path(DAY).exists()
        pulse_early=await q.latest_pulses(DAY,AT-timedelta(seconds=1))
        assert pulse_early["items"]==[] and pulse_early["status"]=="missing"
        pulse_at=await q.latest_pulses(DAY,AT)
        assert {r["code"]:r["status"] for r in pulse_at["items"]}=={c:"unverified",n:"verified"}
        stale=await q.latest_pulses(DAY,AT+timedelta(minutes=10))
        assert all(r["status"]=="stale" for r in stale["items"])
    finally:
        await engine.dispose()


async def test_transient_native_failure_safely_defers_history_fallback(monkeypatch):
    now=[AT]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return now[0]
    async def calendar():return [DAY.isoformat()]
    async def candidates(*args):return [CODE],[]
    async def no_work(*args,**kwargs):pass
    attempts=[]
    async def query(api,params,**kw):
        kw["on_attempt"]()
        attempts.append((api,params))
        if len(attempts)==1:
            return dict(ok=False,code="500",_meta={"remoteCalls":1})
        return dict(ok=True,data=[bar(now[0])])
    for name in ("attempted","circuit","failures"):
        monkeypatch.setattr(q,name,{})
    monkeypatch.setattr(q,"recent_starts",q.deque())
    monkeypatch.setattr(q,"next_remote",None)
    monkeypatch.setattr(q,"datetime",Clock)
    monkeypatch.setattr(q,"candidates",candidates)
    monkeypatch.setattr(q,"stored_calendar",calendar)
    monkeypatch.setattr(q,"seed_local",no_work)
    monkeypatch.setattr(q,"restore_partitions",no_work)
    async def cal(*args):return {}
    monkeypatch.setattr(q,"read_minutes",cal)
    monkeypatch.setattr(q,"record_gap",no_work)
    monkeypatch.setattr(q,"save_minutes",no_work)
    monkeypatch.setattr(q.liangmai,"chart_request",query)
    await q.collect(now[0])
    assert len(attempts)==1
    now[0]+=timedelta(minutes=1,seconds=1)
    await q.collect(now[0])
    assert [api for api,_ in attempts]==["kline_vip_history","kline_vip_history"]
    assert attempts[1][1]["st"]=="20261210093000" and attempts[1][1]["full_code"]=="600198.SH"


def test_exact_gap_requests_keep_all_closed_native_minutes_and_skip_lunch():
    at=AT.replace(hour=13,minute=15)
    due=q.due_minutes(at)
    assert len(due)==135 and due[0].strftime('%H:%M')=='09:31' and due[120].strftime('%H:%M')=='13:01'
    target=due[7:28]
    present=set(due)-set(target)-{due[119],due[120]}
    ranges=q.missing_ranges(at,present)
    assert ranges==[target,[due[119]],[due[120]]]
    params=q.minute_request(CODE,'kline_history',target)
    assert params['lt']==21 and params['st'].endswith('093700') and params['et'].endswith('095800')
    raw=[bar(t) for t in due]
    result=q.repair_rows(CODE,'kline_history',raw,at,target)
    assert len(result)==21 and all(r['source_api']=='kline_history' and r['volume_lots']==1000 for r in result)
    assert [q.quote_time(r['minute']) for r in result]==target
    assert q.repair_rows(CODE,'kline_latest',raw,at,target)==[]
    assert not q.repair_rows(CODE,'kline_history',[bar(target[0],full_code='000001.SZ')],at,target)
    # 标准接口维持 60 根连续分段；VIP 2026-12-14 实测单日可一次拉全天，
    # 61 根/跨午休都放行，但超 241 根或跨日仍拒绝。
    for invalid in (due[:61],due[119:121]):
        with pytest.raises(ValueError,match='连续分段'):
            q.minute_request(CODE,'kline_history',invalid)
    assert q.minute_request(CODE,'kline_vip_history',due[:61])['lt']==61
    assert q.minute_request(CODE,'kline_vip_history',due[119:121])['lt']==2
    with pytest.raises(ValueError,match='241'):
        q.minute_request(CODE,'kline_vip_history',due*2)
    cross_day=[due[0],due[0].replace(day=due[0].day+1)]
    with pytest.raises(ValueError,match='单日'):
        q.minute_request(CODE,'kline_vip_history',cross_day)


async def test_scheduler_repairs_older_window_without_relabelling_it_stale(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return AT
    present=q.due_minutes(AT)
    hole=present[3:28]
    async def read(*args):return {CODE:[dict(t=t.isoformat()) for t in present if t not in hole]}
    async def nothing(*args,**kwargs):pass
    async def retrieve(*args):return [CODE],[]
    async def cal():return [str(DAY)]
    calls=[];stored=[]
    async def obtain(api,p,**k):
        k['on_attempt']();calls.append((api,p))
        return dict(ok=True,data=[bar(t) for t in present])
    async def save(code,at,rows):
        stored.extend(rows)
        assert at==AT
    async def impossible(*args,**kw):pytest.fail('successful historical repair was marked stale')
    monkeypatch.setattr(q,'datetime',Clock);monkeypatch.setattr(q,'candidates',retrieve)
    monkeypatch.setattr(q,'stored_calendar',cal);monkeypatch.setattr(q,'seed_local',nothing)
    monkeypatch.setattr(q,'restore_partitions',nothing);monkeypatch.setattr(q,'read_minutes',read)
    monkeypatch.setattr(q,'attempted',{('cal',CODE):AT-timedelta(minutes=2)})
    for name in ('circuit','failures'):monkeypatch.setattr(q,name,{})
    monkeypatch.setattr(q,'recent_starts',q.deque());monkeypatch.setattr(q,'next_remote',None)
    monkeypatch.setattr(q.liangmai,'chart_request',obtain);monkeypatch.setattr(q,'save_minutes',save)
    monkeypatch.setattr(q,'record_gap',impossible)
    await q.collect(AT)
    assert [x[0] for x in calls]==['kline_vip_history'] and calls[0][1]['lt']==25
    assert [q.quote_time(x['minute']) for x in stored]==hole


async def test_verified_local_parquet_repair_uses_read_time_and_exact_native_rows(tmp_path,monkeypatch):
    from app.chart_feed.store import ParquetStore, _replace

    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return AT

    monkeypatch.setattr(q,'datetime',Clock)
    monkeypatch.setattr(q,'partition_revisions',{})
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path))
    day=str(DAY)
    path=ParquetStore()._path(CODE,day,'1m')
    path.parent.mkdir()
    def entry(offset,source='kline_vip_history',**fields):
        stamp=(AT+timedelta(minutes=offset)).replace(second=0)
        return dict(dict(code=CODE,date=day,time=stamp.isoformat(),frequency='1m',source=source,
                    open=10.,high=10.,low=10.,close=10.,volume_lots=1000.,amount_yuan=1e6),**fields)
    existing=entry(-4)
    _replace(path,[entry(-5),existing,entry(-3,source='market_snapshot_all'),
                   entry(-2,code='000555'),entry(-1,frequency='5m'),entry(1)],{})
    read_calls=[]
    async def read(codes,day,asof):
        read_calls.append(codes)
        return {CODE:[{'t':existing['time']}]}
    writes=[]
    async def save(code,at,rows,day=None):
        writes.extend((code,at,r) for r in rows)
        return len(rows)
    monkeypatch.setattr(q,'read_minutes',read)
    monkeypatch.setattr(q,'save_minutes',save)
    assert await q.restore_partitions(day,[CODE],AT)=={CODE:1}
    assert await q.restore_partitions(day,[CODE],AT)=={}
    assert read_calls==[[CODE]]
    [(code,receipt,row)]=writes
    assert code==CODE and receipt==AT
    assert row['minute']==entry(-5)['time'] and row['source_api']=='local_parquet:kline_vip_history'
    assert row['volume_lots']==1000. and row['amount']==1e6


# --- P0-2：跨日修复按业务日过滤，收件时间保持真实落库时刻 ---------------------

def test_cross_day_repair_filters_by_business_day_not_receipt_day():
    """历史日修复：normalized_minutes 用收件日(now)过滤会把历史行全丢。
    day= 显式业务日后，历史行保留，observed_at 仍是真实收件时刻；
    当日 provisional 行仍被 floor 拒绝（不放宽当日规则）。"""
    receipt=datetime(2026,12,13,10,30,0,tzinfo=SH)   # 今天（周日）修复
    hist=datetime(2026,12,11,10,0,0,tzinfo=SH)       # 历史交易日
    raw=[bar(hist-timedelta(minutes=i)) for i in range(3)]
    # 旧行为：按收件日过滤 → 全丢
    assert q.normalized_minutes(CODE,raw,"kline_history",receipt,latest_only=False)==[]
    clean=q.normalized_minutes(CODE,raw,"kline_history",receipt,latest_only=False,day=hist.date())
    assert len(clean)==3
    assert all(r['minute'][:10]=='2026-12-11' for r in clean)
    # 业务日=收件日时 floor 语义不变：未走完的当前分钟仍被拒
    live=datetime(2026,12,11,10,40,1,tzinfo=SH)
    raw2=[bar(live.replace(second=0)),bar(live.replace(second=0)+timedelta(minutes=1))]
    clean2=q.normalized_minutes(CODE,raw2,"kline_latest",live,latest_only=False,day=live.date())
    assert len(clean2)==1 and clean2[0]['minute'][11:16]=='10:40'
    # repair_rows 同样透传业务日
    slots=[hist-timedelta(minutes=i) for i in range(3)]
    rows=q.repair_rows(CODE,'kline_history',raw,receipt,slots,day=hist.date())
    assert len(rows)==3
    assert q.repair_rows(CODE,'kline_history',raw,receipt,slots)==[]
    assert q.normalized_minutes(CODE,raw,"kline_history",hist-timedelta(days=1),day=hist.date())==[]


async def test_cross_day_save_minutes_keeps_real_receipt_and_business_day(tmp_path,monkeypatch,p02_db):
    """save_minutes(day=历史日)：trade_date=业务日、observed_at=真实收件时刻，
    归档门槛按业务日判断；as-of 读取在收件时刻之前不可见、之后可见。"""
    from app.database import engine
    monkeypatch.setenv("GUANMAI_MARKET_MINUTE_ROOT",str(tmp_path))
    receipt=datetime(2026,12,13,10,30,0,tzinfo=SH)
    hist=datetime(2026,12,11,10,0,0,tzinfo=SH)
    raw=[bar(hist-timedelta(minutes=i)) for i in range(3)]
    clean=q.normalized_minutes(CODE,raw,"kline_history",receipt,latest_only=False,day=hist.date())
    try:
        with pytest.raises(ValueError,match='业务日'):
            await q.save_minutes(CODE,receipt,clean,day=receipt.date())
        with pytest.raises(ValueError,match='收件时间'):
            await q.save_minutes(CODE,hist-timedelta(days=1),clean,day=hist.date())
        assert await q.save_minutes(CODE,receipt,clean,day=hist.date())==3
        # 幂等：同源同收件时刻重放 0 新增
        assert await q.save_minutes(CODE,receipt,clean,day=hist.date())==0
        async with engine.connect() as db:
            rows=(await db.execute(text("""SELECT trade_date,observed_at,minute FROM wb_market_minute_calibration
                WHERE code=:c ORDER BY minute"""),dict(c=CODE))).mappings().all()
        assert len(rows)==3
        assert all(str(r['trade_date'])=='2026-12-11' for r in rows)
        assert all(r['observed_at'].astimezone(SH)==receipt for r in rows)
        # as-of：收件之前不可见（历史行也是今天才落库），收件之后可见
        before=await q.read_minutes([CODE],'2026-12-11',receipt-timedelta(seconds=1))
        assert before[CODE]==[]
        after=await q.read_minutes([CODE],'2026-12-11',receipt)
        assert len(after[CODE])==3
        assert all(r['observed_at']==receipt.isoformat() for r in after[CODE])
        # 归档门槛按业务日：历史日已归档 → 拒绝再写
        assert await archive.archive_day(hist.date(),calibrated=True)==3
        with pytest.raises(ValueError,match="already archived"):
            await q.save_minutes(CODE,receipt,clean,day=hist.date())
        # 收件日(今天)没有归档，不影响其它业务日写入路径的判断
        assert not archive.calibrated_path(receipt.date()).exists()
    finally:
        await engine.dispose()


async def test_historical_pg_packet_keeps_received_time(tmp_path,monkeypatch,p02_db):
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path))
    monkeypatch.setattr(q,'local_cursor',{})
    receipt=AT+timedelta(days=1)
    async with p02_db.begin() as db:
        await db.execute(text("""INSERT INTO wb_evidence_history
            (api,trade_date,status,payload,row_count,fetched_at)
            VALUES (:api,:day,'ready',CAST(:rows AS jsonb),1,:at)"""),
            dict(api='chart_intraday_1:'+CODE,day=str(DAY),rows=json.dumps([bar()]),at=receipt))
    await q.seed_local(str(DAY),[CODE],receipt)
    assert (await q.read_minutes([CODE],DAY,AT))[CODE]==[]
    [row]=(await q.read_minutes([CODE],DAY,receipt))[CODE]
    assert row['observed_at']==receipt.isoformat() and row['t'].startswith(str(DAY))


async def test_repair_cli_windows_meter_and_budget_stop(tmp_path,monkeypatch,p02_db):
    """Exercise the CLI queue without real credentials, HTTP, or a shared database."""
    import importlib.util
    import sys
    from types import SimpleNamespace
    from app.liangmai.contracts import prepare
    monkeypatch.setattr(sys,'path',list(sys.path))
    spec=importlib.util.spec_from_file_location('repair_cli',Path(__file__).resolve().parents[2]/'tools/repair_candidate_minutes.py')
    cli=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path/'minutes'))
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'charts'))
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return AT
    monkeypatch.setattr(cli,'datetime',Clock)
    async def measure(codes,day,asof,end):
        local=await q.read_minutes(codes,day,asof)
        return {c:cli.coverage(local[c],end) for c in codes}
    monkeypatch.setattr(cli,'measure',measure)
    requests=[]
    async def noop():pass
    async def request(api,params,*,on_attempt,priority,**kwargs):
        assert priority=='calibration'
        prepare(api,params)
        requests.append((api,params['st'][-6:],params['et'][-6:],params['lt']))
        if len(requests)==2:
            return dict(ok=False,code=429,_meta=dict(remoteCalls=0))
        on_attempt()
        return dict(ok=True,data=[bar(t) for t in q.due_minutes(AT)],_meta=dict(remoteCalls=1))
    monkeypatch.setattr(q,'liangmai',SimpleNamespace(connect=noop,close=noop,chart_request=request))
    before=tmp_path/'before.json'
    cli.save(before,dict(day=str(DAY),cutoff=AT.isoformat(),codes=[CODE],before={CODE:cli.coverage([],AT)}))
    await cli.repair(SimpleNamespace(output=tmp_path,max_calls=4),AT,DAY,before)
    assert requests==[('kline_vip_history','093000','103000',60),('kline_vip_history','103000','104000',10)]
    report=json.loads((tmp_path/f'{DAY}-候选校轨-补后.json').read_text())
    assert report['after'][CODE]['calibrated']==60
    assert report['upstream_calls']==1 and report['stopped']=='429'


async def test_cross_day_restore_partitions_repairs_historical_session(tmp_path,monkeypatch,p02_db):
    """restore_partitions 跨日：今天(now)修复历史分区，历史行不再被收件日过滤丢弃。"""
    from app.chart_feed.store import ParquetStore, _replace
    receipt=datetime(2026,12,13,10,30,0,tzinfo=SH)
    hist_day='2026-12-11'
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return receipt
    monkeypatch.setattr(q,'datetime',Clock)
    monkeypatch.setattr(q,'partition_revisions',{})
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart'))
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path/'minutes'))
    path=ParquetStore()._path(CODE,hist_day,'1m')
    path.parent.mkdir(parents=True)
    def entry(offset):
        stamp=datetime.fromisoformat(f'{hist_day}T10:00:00+08:00')+timedelta(minutes=offset)
        return dict(code=CODE,date=hist_day,time=stamp.strftime('%Y-%m-%d %H:%M:%S'),frequency='1m',
                    source='kline_vip_history',open=10.,high=10.,low=10.,close=10.,
                    volume_lots=1000.,amount_yuan=1e6)
    _replace(path,[entry(-2),entry(-1),entry(0)],{})
    async def read(codes,day,asof):return {CODE:[]}
    monkeypatch.setattr(q,'read_minutes',read)
    from app.database import engine
    try:
        counts=await q.restore_partitions(hist_day,[CODE],receipt)
        assert counts=={CODE:3}
        # 二次调用：分区修订未变 → 0 变更
        assert await q.restore_partitions(hist_day,[CODE],receipt)=={}
        async with engine.connect() as db:
            rows=(await db.execute(text("""SELECT trade_date,observed_at,source_api FROM wb_market_minute_calibration
                WHERE code=:c"""),dict(c=CODE))).mappings().all()
        assert len(rows)==3
        assert all(str(r['trade_date'])==hist_day for r in rows)
        assert all(r['observed_at'].astimezone(SH)==receipt for r in rows)
        assert all(r['source_api']=='local_parquet:kline_vip_history' for r in rows)
    finally:
        await engine.dispose()


@pytest.fixture(scope='module')
def p02_postgres(tmp_path_factory):
    """一次性 PostgreSQL：仅供 P0-2 跨日 DB 用例，不触碰生产 guanmai_reference/guanmai。"""
    import shutil, subprocess
    if os.geteuid()==0 or not shutil.which('pg_config'):
        pytest.skip('temporary PostgreSQL needs non-root and server binaries')
    bin_dir=Path(subprocess.check_output(['pg_config','--bindir'],text=True).strip())
    if not (bin_dir/'initdb').is_file():
        pytest.skip('PostgreSQL server binaries not installed')
    root=tmp_path_factory.mktemp('p02pg')
    data=str(root/'pg')
    subprocess.run([bin_dir/'initdb','-D',data,'-A','trust','--no-sync'],check=True,capture_output=True)
    subprocess.run([bin_dir/'pg_ctl','-D',data,'-o',f"-k {root} -c listen_addresses='' -c fsync=off",
                    '-l',str(root/'pg.log'),'-w','start'],check=True,capture_output=True)
    try:
        yield str(root)
    finally:
        # fast shutdown: an aborted test can leave a stuck transaction that
        # smart shutdown would wait on for 60s before failing.
        subprocess.run([bin_dir/'pg_ctl','-D',data,'-m','fast','-w','stop'],capture_output=True)


@pytest.fixture
async def p02_db(p02_postgres,monkeypatch):
    """替换 app.database.engine 指向一次性簇；按仓库真实 alembic 迁移建表。"""
    import importlib.util
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.ext.asyncio import create_async_engine
    import app.database as database
    import app.services.market_minute_store as store_module
    db=create_async_engine('postgresql+asyncpg:///postgres',connect_args={'host':p02_postgres})
    migrations=('20260917_workbench','20260917_archive','20261210_market_minute','20261210_calibration')
    def install(conn):
        # module-scoped cluster, function-scoped install: start from empty schema
        conn.execute(text('DROP SCHEMA public CASCADE'))
        conn.execute(text('CREATE SCHEMA public'))
        for name in migrations:
            path=Path(__file__).resolve().parents[1]/'alembic/versions'/f'{name}.py'
            spec=importlib.util.spec_from_file_location(name,path)
            migration=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
    async with db.begin() as conn:
        await conn.run_sync(install)
    for module in (q,database,archive,store_module):
        if hasattr(module,'engine'):
            monkeypatch.setattr(module,'engine',db)
    yield db
    await db.dispose()
