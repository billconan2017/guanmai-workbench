"""Offline, end-of-day Kronos study for the rows visible in the workbench.

No training, validation claims, orders, account or trading database writes.
This is separate from the historical K0 qualification job and its P1/S5 gates.
"""
import argparse
from datetime import date, datetime
import fcntl
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from urllib.request import ProxyHandler, build_opener
import zipfile
from zoneinfo import ZoneInfo

import kronos_k0 as model
from kronos_k0_data import Prices, ROOT, read_csv

SH = ZoneInfo("Asia/Shanghai")
OUTPUT = Path(os.getenv("GUANMAI_KRONOS_DAILY", Path.home()/".local/share/guanmai/research/kronos_daily"))
SOURCE = ROOT/"base"
VERSION = "kronos-close-study-v1"
HORIZON = 5
BATCH_SIZE = 16


def now():
    return datetime.now(SH)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def atomic(path, data):
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def calendar():
    rows = read_csv(SOURCE/"A股交易基础数据"/"交易日历.csv")
    return sorted({date.fromisoformat(r["日期"]).isoformat() for r in rows
                   if r["交易所"] == "SSE" and r["是否交易"] == "交易"})


def schedule(days, at, requested=None):
    today = at.date().isoformat()
    if today in days and "09:00" <= at.strftime("%H:%M") < "15:01":
        raise ValueError("交易时段不运行离线研究")
    closed = [d for d in days if d < today or (d == today and at.hour >= 15)]
    if not closed or not days or days[-1] < today:
        raise ValueError("本地交易日历越界")
    day = requested if requested is not None else closed[-1]
    if day not in closed:
        raise ValueError("切点尚未收盘或不是交易日")
    i = days.index(day)
    future = days[i+1:i+HORIZON+1]
    if len(future) != HORIZON:
        raise ValueError("五日预测缺少未来交易日历")
    return day, future


def local(endpoint, day):
    url = f"http://127.0.0.1:8899/api/workbench/{endpoint}?day={day}"
    with build_opener(ProxyHandler({})).open(url, timeout=20) as response:
        return json.load(response)


def selection(day):
    preparation = local("preparation", day)
    if preparation["window"]["signal_date"] != day or preparation.get("provisional"):
        raise ValueError("所选日的盘后名单尚未生成")
    plans = local("plans", day)
    groups = {
        "candidates": preparation["rows"],
        "watch": preparation["observation"]["rows"],
        "plans": [v for v in plans["items"] if v["trade_date"] <= day],
    }
    codes = {k: sorted({str(v["code"]) for v in rows}) for k, rows in groups.items()}
    if not codes["candidates"] or any(not re.fullmatch(r"[0-9]{6}", c) for group in codes.values() for c in group):
        raise ValueError("缺少可用候选或股票代码无效")
    return codes, [dict(api=r["api"], status=r["status"], at=r.get("fetched_at"))
                   for r in preparation.get("sources", [])]


def symbol(code):
    if code.startswith("6"):
        return code+".SH"
    if code.startswith(("0", "3")):
        return code+".SZ"
    if code.startswith(("4", "8", "92")):
        return code+".BJ"
    raise ValueError("非已核证券代码")


class ResearchPrices(Prices):
    def __init__(self):
        # The older top-level factor ZIP is a frozen archive. This is the current daily import.
        self.factors = zipfile.ZipFile(SOURCE/"复权因子_tushare"/"复权因子.zip")


def features(day, days, codes):
    prices = ResearchPrices()
    valid_days = set(days)
    batch = []
    skipped = {}
    try:
        for code in codes:
            try:
                ts, x = prices.features(symbol(code), day)
                if (len(ts) != 400 or len(x) != 400 or ts[-1] != day
                        or ts != sorted(set(ts)) or not set(ts) <= valid_days
                        or not all(len(row) == 6 and all(math.isfinite(p) and p > 0 for p in row) for row in x)):
                    raise ValueError("截止时间、交易日或六字段异常")
                batch.append((code, ts, x))
            except (ValueError, KeyError, OSError, zipfile.BadZipFile) as exc:
                skipped[code] = (str(exc) if isinstance(exc, ValueError) else "本地行情或复权数据未核")[:95]
    finally:
        prices.close()
    return batch, skipped


def infer(batch, day, days, future):
    torch, engine = model.load_runtime()
    torch.use_deterministic_algorithms(True)
    runtime = dict(torch=str(torch.__version__), gpu=torch.cuda.get_device_name(0), cuda=torch.version.cuda)
    predictions = {}
    batches = []
    for n in range(0, len(batch), BATCH_SIZE):
        group = batch[n:n+BATCH_SIZE]
        tag = (VERSION, n)
        target, paths, secs = model.predict(torch, engine, group, days, day, HORIZON, tag)
        if target != future or len(paths) != len(group):
            raise ValueError("模型日期或批量不匹配")
        batches.append(dict(start=n, seed=model.seed(day,HORIZON,tag), seconds=round(secs,4)))
        for (code, _, x), path in zip(group, paths):
            if len(path)!=HORIZON or not all(math.isfinite(p) and p>0 for p in path):
                raise ValueError("预测值未核")
            predictions[code] = dict(close=x[-1][3], path=path, factor=path[-1]/x[-1][3]-1)
        print(f"Kronos {day} {len(predictions)}/{len(batch)}",flush=True)
    return predictions, batches, runtime


def existing(path, day):
    if not path.is_file():
        return {}
    data = json.loads(path.read_bytes())
    if data.get("day") != day or data.get("version") != VERSION or not data.get("items"):
        raise ValueError("已有版本不兼容，保留原结果")
    return data


def run(root, day, days, future, repeat=False):
    dest = root/"factors"/(day+".json")
    previous = existing(dest,day)
    if previous.get("status")=="ready" and not repeat:
        return {"status":"reused","day":day,"count":len(previous["items"]),"available_at":previous["available_at"]}
    start = now().isoformat()
    groups, sources = selection(day)
    codes = sorted(set().union(*groups.values()))
    batch, skipped = features(day, days, codes)
    if not batch:
        raise ValueError("当日可核的400根复权六字段输入为空，未发布")
    fingerprint = hashlib.sha256(encode([VERSION,day,future,codes,batch])).hexdigest()
    if previous.get("input_sha256")==fingerprint and not repeat:
        return {"day":day,"status":"reused_partial","count":len(previous["items"]),"skipped":len(skipped),
                "available_at":previous["available_at"]}
    if previous and not set(previous["items"]).issubset({c for c,_,_ in batch}):
        raise ValueError("本轮有效覆盖下降，保留上次结果")
    weights = {k:dict(revision=v.name, sha256=digest(v/"model.safetensors"), config_sha256=digest(v/"config.json"))
               for k,v in model.WEIGHTS.items()}
    pred,batches,runtime = infer(batch,day,days,future)
    values = {c:p["factor"] for c,p in pred.items()}
    if repeat:
        if not previous or previous["input_sha256"]!=fingerprint or previous["items"]!=values:
            raise ValueError("独立重算与原始结果不一致，未覆盖")
        return dict(day=day,status="verified",same_predictions=len(values),input_sha256=fingerprint)
    run_id=now().strftime("%Y%m%dT%H%M%S%f")
    evidence=dict(day=day,version=VERSION,run_id=run_id,started_at=start,features=model.FEATURES,history=400,
                  adjustment="qfq_at_cutoff",volume_unit="手",amount_unit="元",horizon=5,future=future,
                  codes=groups,sources=sources,skipped=skipped,input_sha256=fingerprint,inputs=batch,
                  runtime=runtime,model=weights,model_source=digest(model.MODEL_CODE/"model"/"kronos.py"),
                  tool_sha256=digest(Path(__file__)),wrapper_sha256=digest(Path(model.__file__)),
                  base_seed=model.SEED, sample_count=5, batch_size=BATCH_SIZE,batches=batches,
                  source_files=[str(ROOT/"stock/A股数据"),str(SOURCE/"复权因子_tushare/复权因子.zip")],
                  predictions=pred,completed_at=now().isoformat())
    run_dir=root/"runs"/day/run_id
    atomic(run_dir/"evidence.json.gz",gzip.compress(encode(evidence),compresslevel=4,mtime=0))
    available=now()
    counts={g:dict(total=len(c),scored=len(set(c)&values.keys())) for g,c in groups.items()}
    result=dict(version=VERSION,run_id=run_id,day=day,kind="research",status="partial" if skipped else "ready",
                research_only=True,model="Kronos-base",horizon=HORIZON,target=future[-1],
                built_at=available.isoformat(),available_at=available.isoformat(),
                backfilled=available.date().isoformat()!=day,input_sha256=fingerprint,
                counts=counts,items=values,missing=skipped)
    atomic(run_dir/"result.json",encode(result))
    atomic(dest,encode(result))
    return {k:v for k,v in result.items() if k not in ("items","missing")}|dict(count=len(values),skipped=len(skipped))


def scheduled(root, days, at):
    """Retry at most two earlier *attempted* cutoffs, never fabricate a new history."""
    if at.date().isoformat() in days and "09:00" <= at.strftime("%H:%M") < "15:01":
        # Persistent user timers can be activated on the first intraday login.
        return [{"status":"skipped_session"}]
    latest,_ = schedule(days, at)
    pending = root/"pending"
    index = days.index(latest)
    todo = [latest] + [d for d in reversed(days[max(0,index-2):index])
                       if (pending/(d+".json")).is_file()]
    results=[]
    for d in todo:
        marker=pending/(d+".json")
        # A late or missing file on the current session must not suppress a previous retry.
        try:
            _,target=schedule(days, at, d)
            result=run(root,d,days,target)
        except Exception as exc:
            # No HTTP bodies or environment values are copied into the audit trail.
            result=dict(day=d,status="failed",error=type(exc).__name__)
        retry = result["status"] in ("failed","reused_partial","partial")
        if retry:
            atomic(marker,encode(dict(checked_at=now().isoformat(),**result)))
        else:
            marker.unlink(missing_ok=True)
        results.append(result)
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day",help="指定已收盘的交易日，默认最近收盘日")
    parser.add_argument("--verify",action="store_true",help="独立重算，禁止覆盖结果")
    args=parser.parse_args()
    os.umask(0o077)
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG",":4096:8")
    days=calendar()
    OUTPUT.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (OUTPUT/".publish.lock").open("a") as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.day or args.verify:
            day,future=schedule(days,now(),args.day)
            results=[run(OUTPUT,day,days,future,args.verify)]
        else:
            results=scheduled(OUTPUT,days,now())
        for result in results:
            print(json.dumps(result,ensure_ascii=False))
        if any(r["status"]=="failed" for r in results):
            raise SystemExit(2)


if __name__=="__main__":
    main()
