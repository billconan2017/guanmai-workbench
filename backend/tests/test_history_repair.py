"""No vendor, production storage or account dependency."""
import asyncio
from datetime import datetime, timedelta
import gzip
import importlib.util
import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from app.services import daily_warehouse as daily
from app.services import history_repair as repair
from app.services.data_evidence import SH

spec = importlib.util.spec_from_file_location("history_cli", Path(__file__).resolve().parents[2] / "scripts/backfill_local_history.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
A, B, C = "2026-09-21", "2026-09-22", "2026-09-23"
AT = datetime.fromisoformat("2026-12-10T17:20:00+08:00")


@pytest.fixture
def wh(tmp_path,monkeypatch):
    monkeypatch.setattr(daily,"ROOT",tmp_path)
    connection = daily.connect()
    yield connection
    connection.close()


def bar(d, p=10):
    return dict(t=d, o=p,h=p+1,l=p-1,c=p,v=10,a=2000,sf=0)


def existing(wh):
    rows=[dict(bar(A),extra_field_from_old_ingest="保留")]
    with wh:
        wh.execute("INSERT INTO series VALUES(?,?,?,?,?)",("600198","f","oldest","legacy",json.dumps(rows)))
    return rows


def test_daily_append_never_modifies_old_rows_and_is_idempotent(wh):
    old=existing(wh)
    params=repair.daily_params(wh,"600198",B,C)
    assert params==dict(full_code="600198.SH",cq="f",interval="d",st="20260921",et="20260923")
    raw=[bar(C),bar(A),bar(B),bar(C)]
    assert repair.merge_daily(wh,"600198",[B,C],B,C,raw,AT.isoformat()) == ("complete",2,"")
    first=wh.execute("SELECT payload FROM series").fetchone()[0]
    assert json.loads(first)[0]==old[0]
    assert repair.merge_daily(wh,"600198",[B,C],B,C,raw,AT.isoformat()) == ("complete",0,"")
    assert wh.execute("SELECT payload FROM series").fetchone()[0]==first
    assert wh.execute("SELECT status FROM checks").fetchone()[0]=="complete"


@pytest.mark.parametrize("raw", [[bar(B)], [bar(A,12),bar(B)],
                               [dict(bar(A),dm="600199"),bar(B)], [dict(bar(A),cq="n"),bar(B)]])
def test_no_blended_adjustment_or_symbols(wh,raw):
    original=existing(wh)
    with pytest.raises(ValueError):
        repair.merge_daily(wh,"600198",[B],B,B,raw,AT.isoformat())
    assert json.loads(wh.execute("SELECT payload FROM series").fetchone()[0])==original


def test_suspension_and_missing_are_separate(wh):
    suspended={key:0 for key in ("o","h","l","c","v","a")}
    state,n,reason=repair.merge_daily(wh,"600198",[B,C],B,C,[dict(t=B,sf=1,**suspended)],AT.isoformat())
    assert (state,n,reason)==("partial",0,C)
    assert wh.execute("SELECT count(*) FROM series").fetchone()[0]==0
    assert json.loads(wh.execute("SELECT detail FROM checks").fetchone()[0])["suspended"]==[B]


def trades():
    return [{"d":B,"t":"09:31:10","p":11,"v":1},{"d":B,"t":"09:30:17","p":10,"v":3},
            {"d":B,"t":"093001","p":9,"v":1}]


def test_ticks_true_ohlc_order_exchange_time_units_and_no_synthetic_slots():
    bars=repair.tick_rows("600198",B,trades(),AT,5000)
    assert [(b["open"],b["high"],b["low"],b["close"]) for b in bars]==[(9,10,9,10),(11,11,11,11)]
    assert bars[0]["source_at"].isoformat()==B+"T09:30:17+08:00"
    assert bars[0]["minute"].isoformat()==B+"T09:30:00+08:00"
    assert bars[0]["observed_at"]==AT
    assert [(b["volume_native"],b["volume_shares"],b["amount_yuan"],b["quality"]) for b in bars]==[
        (4,400,3900,"verified"),(1,100,1100,"verified")]
    uncertain=repair.tick_rows("600198",B,trades(),AT,10000)
    assert all(b["amount_yuan"] is None and b["volume_shares"] is None and b["quality"]=="unverified" for b in uncertain)
    assert not repair.tick_rows("600198",B,trades()+[dict(trades()[-1],p=8)],AT)[0]["order_exact"]


def test_continuous_tick_fragment_ignores_indications_and_postclose_prints():
    extra = [dict(trades()[0], t=t, v=900) for t in ('09:15:01','11:30:02','15:18:51')]
    bars = repair.tick_rows("600198", B, [*extra,*trades()], AT, 5000)
    assert [bar["minute"].strftime("%H:%M") for bar in bars] == ["09:30","09:31"]
    assert all(bar["quality"] == "verified" for bar in bars)


@pytest.mark.parametrize("bad",[{"d":A},{"d":None},{"p":float("nan")},{"t":"12:05:00"},{"v":-1},{"code":"600199"}])
def test_bad_tick_packet_cannot_be_published(bad):
    with pytest.raises(ValueError):
        repair.tick_rows("600198",B,[dict(trades()[0],**bad)],AT)


def test_publish_subset_preserves_others_and_primary_key(tmp_path):
    fragments=tmp_path/"fragments"
    output=tmp_path/"ticks"/B/"minute.parquet"
    for code in ("600198","002536"):
        bars=repair.tick_rows(code,B,trades(),AT,5000)
        repair.write_fragment(fragments/f"{code}.parquet",bars)
    assert repair.publish_day(output,fragments.glob("*.parquet"))==4
    assert repair.publish_day(output,[fragments/"600198.parquet"])==4
    pub=pq.ParquetFile(output)
    assert pub.schema_arrow.metadata=={b"dataset":b"market_tick_history",b"schema_version":b"1",b"adjustment":b"n"}
    assert pub.num_row_groups==2
    assert len({(r["minute"],r["code"]) for r in pub.read().to_pylist()})==4


def test_durable_raw_resume_no_duplicate_upstream_after_crash_or_lost_fragment(wh,tmp_path,monkeypatch):
    progress=cli.journal(tmp_path/"progress.sqlite3")
    called=[]
    async def fetch(dataset,params):
        called.append((dataset,params))
        return {"ok":True,"data":trades()}
    key=(repair.TICKS,B,B,"600198")
    original=repair.write_fragment
    def interrupted(*args):
        raise OSError("interrupted")
    monkeypatch.setattr(repair,"write_fragment",interrupted)
    with pytest.raises(OSError):
        asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,fetch))
    assert progress.execute("SELECT status FROM jobs").fetchone()[0]=="pending"
    raw=next((tmp_path/"raw").rglob("*.gz"))
    with gzip.open(raw,"rt") as f:
        assert json.load(f)["data"]==trades()
    monkeypatch.setattr(repair,"write_fragment",original)
    assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,fetch))==("partial",0)
    assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,fetch))==("skipped",0)
    (tmp_path/"fragments"/B/"600198.parquet").unlink()
    assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,fetch))==("partial",0)
    assert len(called)==1
    progress.close()


def test_cooldown_resume_and_actual_coverage_report(wh,tmp_path):
    progress=cli.journal(tmp_path/"progress.sqlite3")
    calls=[]
    async def fetch(dataset,params):
        calls.append(params)
        return {"ok":False,"code":502} if len(calls)==1 else {"ok":True,"data":[bar(B)]}
    key=(repair.DAILY,B,B,"600198")
    now=datetime.now(SH)
    assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,fetch,now=now))==("retry",1)
    assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,fetch,now=now))==("skipped",0)
    assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,fetch,now=now+timedelta(hours=2)))==("complete",1)
    result=cli.summarize(tmp_path,tmp_path/"minutes",[B],repair.DAILY,B,B,{"600198"})
    assert result["processed_all"] and not result["target_met"] and result["series_at_end"]==1 and result["complete_pct"]==100
    progress.close()


def test_market_hours_stop_boundaries_and_unknown_dates():
    for hour in ("09:00","11:34","13:00","15:34"):
        assert cli.exchange_open(datetime.fromisoformat(B+"T"+hour),[B])
    assert not cli.exchange_open(datetime.fromisoformat(B+"T15:35"),[B])
    assert cli.exchange_open(datetime.fromisoformat(C+"T20:00"),[B])


def test_inflight_slot_is_cancelled_at_morning_cutoff():
    calls=[]
    async def waiting(*args):
        calls.append("queued")
        await asyncio.sleep(0.05)
        calls.append("attempted")
    async def simulate():
        with pytest.raises(asyncio.TimeoutError):
            await cli.night_fetch(waiting,"unused",{},[B,C],datetime.fromisoformat(B+"T08:59:59.999000+08:00"))
        with pytest.raises(asyncio.TimeoutError):
            await cli.night_fetch(waiting,"unused",{},[B,C],datetime.fromisoformat(B+"T09:00:00+08:00"))
    asyncio.run(simulate())
    assert calls==["queued"]


@pytest.mark.parametrize("gateway_code,expected",[(401,"paused_auth"),(403,"paused_auth"),("token_missing","paused_auth"),(429,"paused_rate"),(60036,"paused_rate")])
def test_global_circuits(wh,tmp_path,gateway_code,expected):
    with cli.closing(cli.journal(tmp_path/"progress.sqlite3")) as progress:
        async def unavailable(*args):
            return dict(ok=False,code=gateway_code,_meta={"retryAfterSeconds":900})
        state,n=asyncio.run(cli.run_one(progress,wh,tmp_path,[B],(repair.TICKS,B,B,"600198"),unavailable))
        assert (state,n)==(expected,1)
        retry=progress.execute("SELECT retry_at FROM jobs").fetchone()[0]
        assert datetime.fromisoformat(retry)>datetime.now(SH)+timedelta(minutes=14)


def test_nightly_decisions_probe_deferral_and_terminal_stops():
    path=Path(__file__).resolve().parents[2]/"scripts/nightly_history_repair.py"
    spec=importlib.util.spec_from_file_location("nightly_runner",path)
    runner=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    report={"stop":"finished","processed_all":True,"dataset":repair.TICKS,"minutes":{B:{"rows":3}}}
    assert runner.on_result(report,True,0)==("advance",0)
    assert runner.on_result(dict(report,minutes={}),True,0)==("advance_with_sample_gap",0)
    assert runner.on_result(dict(report,stop="paused_auth"),False,0)==("blocked_auth",0)
    assert runner.on_result(dict(report,stop="paused_rate"),False,2)==("defer_session",3)
    assert runner.on_result(dict(report,stop="trading_window"),False,2)==("trading_window",0)


def test_verified_ranges_and_sparse_minutes(tmp_path,wh):
    root=tmp_path/"mm"
    bars=repair.tick_rows("600198",B,trades(),AT,5000)
    delta=dict(trades()[0],t="13:45:32",p=11)
    bars=repair.tick_rows("600198",B,trades()+[delta],AT,6100)
    frag=tmp_path/"f"/"600198.parquet"
    repair.write_fragment(frag,bars)
    repair.publish_day(root/"ticks"/B/"minute.parquet",[frag])
    report=cli.summarize(tmp_path,root,[B],repair.TICKS,B,B,{"600198"})
    day=report["minutes"][B]
    assert day["rows"]==day["verified_rows"]==day["verified_order_exact_rows"]==3
    assert day["verified_first_minute"]==B+"T09:30:00+08:00" and day["verified_last_minute"]==B+"T13:45:00+08:00"
    assert report["unique_rows_per_day_ceiling"]==257


def test_k0_gate_uses_verified_preflight_and_offmarket_window(tmp_path,monkeypatch):
    path=Path(__file__).resolve().parents[2]/"scripts/nightly_history_repair.py"
    spec=importlib.util.spec_from_file_location("runner_k0",path)
    runner=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    assert runner.model_seconds(datetime.fromisoformat(B+"T09:00:00+08:00"))==0
    assert runner.model_seconds(datetime.fromisoformat(B+"T08:59:59+08:00"))==1
    assert runner.model_seconds(datetime.fromisoformat(B+"T18:45:00+08:00"))>0
    monkeypatch.setattr(runner,"model_seconds",lambda now:3600)
    monkeypatch.setattr(runner,"OUT",tmp_path)
    monkeypatch.setattr(runner,"K0_OUT",tmp_path/"out")
    calls=[]
    def fake(arg,log,timeout):
        calls.append(arg)
        if arg=="--check":
            log.write_text(json.dumps(dict(blocked_reasons=["incomplete"])))
            return 2
        pytest.fail("blocked model started")
    monkeypatch.setattr(runner,"k0_command",fake)
    assert runner.close_with_model(tmp_path/"state",dict(status="collected"))
    assert calls==["--check"]
    assert json.loads((tmp_path/"K0-夜间验收.json").read_text())["status"]=="blocked"
    def approved(arg,log,timeout):
        calls.append(arg)
        if arg=="--check":
            log.write_text(json.dumps(dict(blocked_reasons=[])))
            return 0
        return 3
    monkeypatch.setattr(runner,"k0_command",approved)
    assert runner.close_with_model(tmp_path/"state",dict(status="collected"))
    assert calls[-2:]==["--check","--run"]
    assert json.loads((tmp_path/"K0-夜间验收.json").read_text())["status"]=="did_not_pass"


def test_managed_tick_job_stops_after_three_attempts_and_preserves_gap(wh,tmp_path,monkeypatch):
    failures=[]
    async def record(key,reason):
        failures.append((key,reason))
    async def broken(*args):
        return {"ok":False,"code":"502"}
    monkeypatch.setattr(cli,"record_exhausted",record)
    key=(repair.TICKS,B,B,"600198")
    progress=cli.journal(tmp_path/"progress.sqlite3")
    try:
        results=[asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,broken,
                    managed=True,now=datetime.now(SH)+timedelta(days=i))) for i in range(4)]
        assert results==[("retry",1),("retry",1),("exhausted_transport",1),("skipped",0)]
        assert failures==[(key,"gateway 502")]
    finally:
        progress.close()


def test_verified_tick_fragments_fill_only_missing_local_five_bars(tmp_path,monkeypatch):
    from app.chart_feed.store import ParquetStore
    monkeypatch.setenv("GUANMAI_CHART_ROOT",str(tmp_path/"charts"))
    packet=[{"d":B,"t":f"09:{30+i:02}:01","p":10,"v":10} for i in range(5)]
    rows=repair.tick_rows("600198",B,packet,AT,daily_amount=50000)
    part=tmp_path/"fragments"/B/"600198.parquet"
    repair.write_fragment(part,rows)
    assert cli.publish_fives(part,B,"600198")==1
    assert cli.publish_fives(part,B,"600198")==0
    saved=pq.ParquetFile(ParquetStore()._path("600198",B,"5m")).read().to_pylist()
    assert [(r["time"][-8:],r["volume_lots"],r["amount_yuan"],r["source"]) for r in saved]==[
        ("09:35:00",50,50000,"历史逐笔分钟合成")]


def test_managed_recheck_does_not_refetch_or_extend_due_date(wh,tmp_path,monkeypatch):
    key=(repair.TICKS,B,B,"600198")
    calls=[]
    async def packet(*args):
        calls.append(1)
        return {"ok":True,"data":trades()}
    monkeypatch.setattr(cli,"publish_fives",lambda *args:0)
    with cli.closing(cli.journal(tmp_path/"progress.sqlite3")) as progress:
        assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,packet,managed=True,refetch=True))==("retry_incomplete",1)
        due=progress.execute("SELECT retry_at FROM jobs").fetchone()[0]
        assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],key,packet,managed=True,retry=True,refetch=True))==("unchanged_retry",0)
        assert progress.execute("SELECT retry_at FROM jobs").fetchone()[0]==due
        absent=(*key[:3],"600199")
        assert asyncio.run(cli.run_one(progress,wh,tmp_path,[B],absent,packet,managed=True,retry=True,refetch=True))==("no_local_receipt",0)
    assert calls==[1]


def test_local_missing_code_does_not_trip_transport_circuit(wh,tmp_path,monkeypatch):
    gaps=[]
    async def gap(key,reason):
        gaps.append((key,reason))
    async def missing(*args):
        return {"ok":False,"code":404}
    monkeypatch.setattr(cli,"record_exhausted",gap)
    key=(repair.TICKS,B,B,"600198")
    with cli.closing(cli.journal(tmp_path/"progress.sqlite3")) as db:
        results=[asyncio.run(cli.run_one(db,wh,tmp_path,[B],key,missing,managed=True,
                 now=datetime.now(SH)+timedelta(days=i))) for i in range(4)]
    assert results==[("retry_local",1),("retry_local",1),("exhausted",1),("skipped",0)]
    assert gaps==[(key,"gateway 404")]


def test_20_day_runner_starts_model_after_daily_while_minutes_continue(tmp_path,monkeypatch):
    from threading import Event
    spec=importlib.util.spec_from_file_location("runner_parallel",Path(__file__).resolve().parents[2]/"scripts/nightly_history_repair.py")
    r=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(r)
    event=Event()
    trace=[]
    model_entered=Event()
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return cls(2026,12,10,20,0,tzinfo=SH)
    def model():
        trace.append("k0")
        model_entered.set()
        assert event.wait(3), "minute collection was blocked by K0"
        r.write(tmp_path/"K0任务状态.json",{"k0_result":"did_not_pass"})
    def stage(name):
        trace.append(name)
        if name=="minutes":
            assert model_entered.wait(3)
            event.set()
        return dict(stop="finished",processed_all=True,dataset=repair.DAILY if "daily" in name else repair.TICKS,
                    series_at_end=1,checks={"complete":1},minutes={},run_at=Clock.now().isoformat())
    monkeypatch.setattr(r,"datetime",Clock)
    monkeypatch.setattr(r,"OUT",tmp_path)
    monkeypatch.setattr(r,"model_checkpoint",model)
    monkeypatch.setattr(r,"run",stage)
    monkeypatch.setattr(r.subprocess,"run",lambda *_a,**_kw:None)
    r.main()
    saved=json.loads((tmp_path/"夜间补数状态.json").read_text())
    assert saved["status"]=="collected" and saved["k0_result"]=="did_not_pass" and saved["index"]==4
    assert "tick-probe" in saved["probe_gaps"] and trace.index("k0")>trace.index("daily")
    r.main()
    assert trace.count("k0")==1 and trace.count("minutes")==1


def test_frozen_candidate_gaps_lead_one_full_queue_after_unchanged_probes():
    codes={'600198','600519','300003','002045','000555','300004','002046'}
    wanted={'600198','002046','300004','999999'}
    ordered=cli.queue_order(codes,wanted)
    assert ordered==['300004','002046','600198','300003','002045','000555','600519']
    assert len(ordered)==len(set(ordered))==len(codes)
    assert cli.queue_order(codes,set())==['300003','300004','002045','002046','000555','600198','600519']
    spec=importlib.util.spec_from_file_location('nightly_order',Path(__file__).resolve().parents[2]/'scripts/nightly_history_repair.py')
    runner=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    for name in runner.RANGES:
        args=runner.stage_command(name)
        assert ('--prioritize-candidates' in args)==(name=='daily')
        if name=='daily-probe':
            assert args[-2:]==['--codes','600198,600519']
        if name=='daily':
            assert '--codes' not in args and args[args.index('--max-requests')+1]=='250'


async def test_daily_priority_uses_completed_local_gaps_on_frozen_candidates_and_positions(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from app.chart_feed import local_daily as quote
    from app.services import quote_calibrate

    date1,date2='2026-12-09','2026-12-10'
    before_close=AT.replace(hour=12,minute=0)
    calls=[]
    async def candidates(at,previous):
        assert at==before_close and previous==date1
        return ['300001','600198'],[]
    async def view(code,day,period,mode,at):
        assert (day,period,mode,at.strftime('%Y-%m-%d %H:%M'))==(date1,'day','latest',date1+' 15:01')
        calls.append(code)
        return {'gaps':{'missing_days':{'300001':[date2],'600198':[date1],'002001':[]}[code]}}
    async def execute(stmt,args):
        assert args=={'day':date2,'at':before_close}
        return SimpleNamespace(scalars=lambda:SimpleNamespace(all=lambda:['002001','900001']))
    @asynccontextmanager
    async def connect():
        yield SimpleNamespace(execute=execute)
    monkeypatch.setattr(cli,'engine',SimpleNamespace(connect=connect))
    monkeypatch.setattr(quote,'local_daily',view)
    monkeypatch.setattr(quote_calibrate,'candidates',candidates)
    body=await cli.daily_priority({'300001','600198','002001','000555'},[date1,date2],[date1,date2],date2,before_close)
    assert body==dict(target=date1,pool=2,holdings=['002001'],gaps={'600198':[date1]},unavailable=[])
    assert calls==['002001','300001','600198']


def test_verified_new_vintage_is_separate_and_idempotent(wh):
    original=existing(wh)
    raw=[bar(A,12),bar(B),bar(C)]
    args=(wh,"600198",[B,C],B,C,raw,AT.isoformat())
    assert repair.merge_daily(*args,allow_separate_window=True)==("complete",2,"")
    assert repair.merge_daily(*args,allow_separate_window=True)==("complete",0,"")
    assert json.loads(wh.execute("SELECT payload FROM series").fetchone()[0])==original
    assert wh.execute("SELECT count(*) FROM series_windows").fetchone()[0]==1
    meta=json.loads(wh.execute("SELECT detail FROM checks").fetchone()[0])
    assert meta["storage"]=="independent_qfq_window"
    with pytest.raises(ValueError):
        repair.merge_daily(wh,"600198",[B,C],B,C,[bar(A,12),bar(B)],AT.isoformat(),allow_separate_window=True)


@pytest.mark.asyncio
async def test_bj_history_uses_exchange_endpoint_and_resumes_without_refetch(wh,tmp_path):
    requests=[]
    async def fetch(api, params):
        requests.append((api,params["full_code"]))
        return {"ok":True,"data":[bar(B),bar(C)]}
    jobs=cli.journal(tmp_path/"progress.sqlite3")
    try:
        key=(repair.DAILY,B,C,"920001")
        args=(jobs,wh,tmp_path,[B,C],key,fetch)
        assert await cli.run_one(*args)==("complete",1)
        assert await cli.run_one(*args)==("skipped",0)
        assert requests==[("market_bj_kline","920001.BJ")]
        assert wh.execute("SELECT endpoint FROM series WHERE code='920001'").fetchone()[0]=="market_bj_kline"
        receipt=next((tmp_path/"raw").rglob("*.json.gz"))
        with gzip.open(receipt,"rt") as f:
            assert json.load(f)["source_api"]=="market_bj_kline"
    finally:
        jobs.close()
