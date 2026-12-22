"""Run this dated two-stage repair in bounded chunks. The user timer starts/resumes it."""
import argparse
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from threading import Thread
from zoneinfo import ZoneInfo

SH = ZoneInfo("Asia/Shanghai")
FIRST = datetime(2026,12,10,18,45,tzinfo=SH)
REPO = Path(__file__).resolve().parents[1]
OUT = Path.home()/".local/share/guanmai/research/chart-archive"/"历史补数"
RANGES = {
    "daily-probe": ("daily","2026-09-22","2026-12-10","600198,600519"),
    "daily": ("daily","2026-09-22","2026-12-10",""),
    "tick-probe": ("minutes","2026-12-08","2026-12-08","600519"),
    "minutes": ("minutes","2026-11-13","2026-12-10",""),
}
K0_PY=Path.home()/".local/share/guanmai/kronos-venv/bin/python"
K0_TOOL=REPO/"tools/kronos_k0.py"
K0_OUT=Path.home()/".local/share/guanmai/research/kronos"
TERMINAL = {"collected","blocked_auth","blocked_sample","disk_reserve","blocked_fault","blocked_no_progress","blocked_contract"}


def write(path, data):
    import tempfile
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=".",suffix=".tmp")
    try:
        with os.fdopen(fd,"w") as f:
            json.dump(data,f,ensure_ascii=False,indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def on_result(report, probe, previous_stalls):
    stop=report["stop"]
    if stop=="paused_auth":
        return "blocked_auth",0
    if stop=="blocked_contract":
        return stop,0
    if stop=="disk_reserve":
        return stop,0
    if stop=="trading_window":
        return stop,0
    if stop in ("paused_rate","upstream_unavailable"):
        # Stop for this night after repeated global stalls; timer resumes after the next close.
        return ("defer_session" if previous_stalls>=2 else "backoff"), previous_stalls+1
    if stop=="chunk_limit":
        return "continue",0
    if report["processed_all"]:
        if probe:
            if report["dataset"]=="market_tick_history":
                observed=any(v["rows"]>0 for v in report["minutes"].values())
            else:
                observed=report["series_at_end"]>0 or report["checks"].get("complete",0)>0
            if not observed:
                # An isolated symbol can be suspended, renamed or unavailable. Its exhausted
                # job stays in data_gaps. System-wide faults have distinct stop codes above.
                return "advance_with_sample_gap",0
        return "advance",0
    if not report["calls"] or report["progress"].get("retry",0):
        return ("defer_session" if previous_stalls>=2 else "backoff"), previous_stalls+1
    return "blocked_no_progress",0


def stage_command(name):
    kind,start,end,codes=RANGES[name]
    args=[str(REPO/".venv/bin/python"),str(REPO/"scripts/backfill_local_history.py"),
          kind,"--start",start,"--end",end,"--max-requests","250","--run"]
    if name=="daily":
        args.append("--prioritize-candidates")
    if name=="minutes":
        args.extend(["--expected-sessions","20"])
    if codes:
        args.extend(["--codes",codes])
    return args


def run(name):
    kind,start,end,codes=RANGES[name]
    args=stage_command(name)
    log=OUT/"夜间补数.jsonl"
    report=None
    with log.open("a") as f:
        f.write(json.dumps(dict(launched_at=datetime.now(SH).isoformat(),stage=name))+"\n")
        with subprocess.Popen(args,cwd=REPO,stdout=subprocess.PIPE,text=True) as child:
            for line in child.stdout:
                f.write(line)
                f.flush()
                try:
                    parsed=json.loads(line)
                    if "verification" in parsed:
                        report=parsed["verification"]
                except (ValueError,TypeError):
                    pass
            if child.wait()!=0:
                # Persisted SQLite/Parquet receipts survive exceptions or service restarts.
                raise RuntimeError("importer exited before its acceptance report")
    if not report:
        raise RuntimeError("missing acceptance report")
    # Copies are atomic; a reader always sees one complete version.
    suffix="" if not codes else "_"+hashlib.sha256(",".join(sorted(codes.split(","))).encode()).hexdigest()[:12]
    write(OUT/f"{report['dataset']}_{start}_{end}{suffix}.json",report)
    return report


def model_seconds(now):
    """Use the conservative weekday pre-open cutoff even if the next holiday is unknown."""
    if now.weekday()<5 and "09:00"<=now.strftime("%H:%M")<"15:35":
        return 0
    cutoff=now.replace(hour=9,minute=0,second=0,microsecond=0)
    while cutoff<=now or cutoff.weekday()>=5:
        cutoff+=timedelta(days=1)
    return (cutoff-now).total_seconds()


def k0_command(arg,log_path,timeout):
    # SIGTERM at the next pre-open. No model process can silently survive a rejected gate.
    with log_path.open("w") as output, subprocess.Popen([str(K0_PY),str(K0_TOOL),arg],cwd=REPO,stdout=output) as child:
        try:
            return child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.terminate()
            child.wait()
            return None


def close_with_model(state_file,state):
    p1=state.setdefault("p1_result",state["status"])
    state.update(status="k0_pending",at=datetime.now(SH).isoformat())
    write(state_file,state)
    result=dict(checked_at=datetime.now(SH).isoformat(),p1_result=p1,model_started=False,status="blocked",reasons=[])
    window=model_seconds(datetime.now(SH))
    if window<=0:
        return False
    try:
        log=OUT/"K0-preflight.json"
        check_rc=k0_command("--check",log,min(300,window))
        pre=json.loads(log.read_text()) if check_rc is not None and log.stat().st_size else {}
        reasons=pre.get("blocked_reasons")
        # A nonempty output alone cannot open the gate. Require a successful explicit empty list.
        result.update(preflight_exit=check_rc,reasons=list(reasons) if isinstance(reasons,list) else ["preflight incomplete"])
        if check_rc==0 and reasons==[]:
            window=model_seconds(datetime.now(SH))
            if window<=0:
                return False
            state.update(k0_attempts=state.get("k0_attempts",0)+1)
            write(state_file,state)
            result["model_started"]=True
            code=k0_command("--run",OUT/"K0-夜间执行.log",window)
            result.update(model_exit=code,status={0:"passed",3:"did_not_pass",None:"paused_at_preopen"}.get(code,"blocked"),
                          metrics_file=str(K0_OUT/"metrics.json"))
            if code is None:
                write(OUT/"K0-夜间验收.json",result)
                if state["k0_attempts"]<2:
                    return False
                result.update(status="blocked",reasons=["two complete overnight windows were insufficient"])
            elif code not in (0,3):
                result["reasons"].append("K0 exited before evaluation")
    except (OSError,ValueError,TypeError) as exc:
        result["reasons"].append(type(exc).__name__+": preflight or result unavailable")
    write(OUT/"K0-夜间验收.json",result)
    K0_OUT.mkdir(parents=True,exist_ok=True)
    write(K0_OUT/"K0-夜间前置与执行.json",result)
    state.update(status=p1,k0_result=result["status"])
    write(state_file,state)
    return True


def model_checkpoint():
    model_file=OUT/"K0任务状态.json"
    state=json.loads(model_file.read_text()) if model_file.exists() else {"status":"daily_checked"}
    if not state.get("k0_result"):
        close_with_model(model_file,state)


def finish(state_file,state,model_thread=None):
    # Never lose the completed importer result if a cutoff or a process restart intervenes.
    p1=state.get("p1_result",state["status"])
    state.update(status="awaiting_model",p1_result=p1)
    write(state_file,state)
    if not state.get("k0_result"):
        if model_thread is not None:
            model_thread.join()
        else:
            model_checkpoint()
        model_file=OUT/"K0任务状态.json"
        model=json.loads(model_file.read_text()) if model_file.exists() else {}
        if not model.get("k0_result"):
            return
        state["k0_result"]=model["k0_result"]
    state.update(status=p1)
    write(state_file,state)
    subprocess.run(["systemctl","--user","disable","--now","guanmai-p1-history-20261210.timer"],
                   stdout=subprocess.DEVNULL,check=False)


def main(plan=False):
    now=datetime.now(SH)
    if plan:
        print(json.dumps(dict(first=FIRST.isoformat(),stages=RANGES,chunk=250,live_cutoff="09:00",
                              resume_after="15:35",report_dir=str(OUT),upstream_calls=0,
                              daily_queue="保留两只探针。全市场单队列先补持仓与冻结候选的已结束交易日日线缺口，再按创业板、中小板、其余排序",
                              stage_commands={name:stage_command(name) for name in RANGES},
                              k0_check_before_run=True,k0_runtime=str(K0_PY),k0_output=str(K0_OUT)),ensure_ascii=False))
        return
    if now<FIRST:
        return
    OUT.mkdir(parents=True,exist_ok=True,mode=0o700)
    state_file=OUT/"夜间补数状态.json"
    state=json.loads(state_file.read_text()) if state_file.exists() else {}
    if state.get("status") in ("k0_pending","awaiting_model") or state.get("status") in TERMINAL:
        finish(state_file,state)
        return
    stages=list(RANGES)
    index=int(state.get("index",0))
    stalls=0
    failures=0
    model_thread=None
    while index<len(stages):
        now=datetime.now(SH)
        # The importer also enforces the exchange calendar and cancels a pending call at 09:00.
        if now.weekday()<5 and "09:00"<=now.strftime("%H:%M")<"15:35":
            state.update(status="trading_window",at=now.isoformat())
            write(state_file,state)
            return
        due=state.get("retry_at")
        if due and datetime.fromisoformat(due)>now:
            time.sleep(min(60,(datetime.fromisoformat(due)-now).total_seconds()))
            continue
        stage=stages[index]
        if index>=2 and model_thread is None:
            # GPU runs in its own interpreter alongside the serial history importer.
            # The user service is a singleton. Its non-daemon checkpoint thread keeps
            # the parent alive on a normal exit until a report or the pre-open cutoff.
            model_thread=Thread(target=model_checkpoint,name="offline-k0",daemon=False)
            model_thread.start()
        state.update(index=index,stage=stage,status="running",at=now.isoformat(),retry_at=None)
        write(state_file,state)
        try:
            report=run(stage)
        except (RuntimeError,OSError):
            failures+=1
            if failures>=2:
                state.update(status="blocked_fault",reason="repeated importer fault; inspect user journal")
                finish(state_file,state,model_thread)
                return
            state["retry_at"]=(now+timedelta(minutes=10)).isoformat()
            write(state_file,state)
            continue
        failures=0
        decision,stalls=on_result(report,stage.endswith("-probe"),stalls)
        state.update(status=decision,at=datetime.now(SH).isoformat(),last_report=report["run_at"])
        if decision in ("advance","advance_with_sample_gap"):
            if decision=="advance_with_sample_gap":
                state.setdefault("probe_gaps",{})[stage]=report["run_at"]
            index+=1
            state["index"]=index
        if decision=="backoff":
            now=datetime.now(SH)
            candidate=report.get("next_attempt") or report.get("due_after")
            after=datetime.fromisoformat(candidate) if candidate else now
            state["retry_at"]=max(after,now+timedelta(minutes=min(30,5*2**stalls))).isoformat()
        write(state_file,state)
        if decision in TERMINAL:
            finish(state_file,state,model_thread)
            return
        if decision in ("trading_window","defer_session"):
            return
    state.update(status="collected",at=datetime.now(SH).isoformat())
    finish(state_file,state,model_thread)
    # "collected" means every range was attempted. Scientific acceptance lives in target_met.


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--plan",action="store_true")
    main(cli.parse_args().plan)
