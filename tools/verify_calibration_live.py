"""Passive intraday evidence audit. Reads PostgreSQL, localhost GET and the actual on-host HTTP start meter."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
from datetime import date,datetime,time
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from dotenv import load_dotenv
from sqlalchemy import text

REPO=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/"backend"))
if __name__=="__main__":
    load_dotenv(Path(os.environ.get("GUANMAI_CONFIG",Path.home()/".config/guanmai/runtime.env")))
    base=Path(os.environ.get("GUANMAI_STATE",Path.home()/".local/share/guanmai/postgres"))
    os.environ.setdefault("PG_HOST",str(base/"socket"))
    os.environ.setdefault("PG_PORT","55440")
    os.environ.setdefault("PG_DATABASE","postgres")

from app.database import engine
from app.services.data_evidence import SH
from app.services.market_minute_coverage import latest_coverage

OUT=Path.home()/".local/share/guanmai/research/chart-archive"


def meter(path,start,stop,production_since=None):
    if not path.is_file():
        return {"available":False,"reason":"计数文件尚不存在"}
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"gateway_attempts","gateway_meter"}<=tables:
            return {"available":False,"reason":"历史版本没有真实请求计数表"}
        row=db.execute("SELECT since FROM gateway_meter WHERE id=1").fetchone()
        if not row:
            return {"available":False,"reason":"尚无计数起始时间"}
        since=datetime.fromisoformat(row[0]).astimezone(SH)
        first=start.hour*60+start.minute
        last=stop.hour*60+stop.minute
        # Counters are per clock minute, not per second. Include the current minute
        # only for a live check; a historical cutoff inside a minute cannot isolate exact calls.
        rows=db.execute("""SELECT minute,kind,api,n FROM gateway_attempts
                        WHERE day=? AND minute BETWEEN ? AND ? ORDER BY minute,kind,api""",
                        (start.date().isoformat(),first,last)).fetchall()
    groups=Counter();minutes=Counter();table=[]
    for minute,kind,api,n in rows:
        hm=f"{minute//60:02}:{minute%60:02}"
        groups[kind,api]+=n;minutes[hm,kind]+=n
        table.append(dict(minute=hm,kind=kind,api=api,starts=n))
    return dict(available=True,meter_since=since.isoformat(),covers_window_start=since<=start,
                measured_through_clock_minute=stop.strftime("%H:%M"),total_starts=sum(groups.values()),
                interpretation="meter_since为首个使用新计数器的客户端；若生产进程后来才发布，未接入期间旧流量不可恢复。",
                production_meter_verified_since=production_since.isoformat() if production_since else None,
                complete_window_starts=(sum(groups.values()) if production_since and max(since,production_since)<=start else None),
                by_api=[dict(kind=k,api=a,starts=n) for (k,a),n in sorted(groups.items())],
                calibration_peak_starts_per_clock_minute=max((v for (_,k),v in minutes.items() if k=="calibration"),default=0),
                calibration_minute_limit=60,by_minute=table)


def local_get(route):
    try:
        with urlopen("http://127.0.0.1:8899/api/workbench/"+route, timeout=5) as result:
            return dict(status=result.status,data=json.load(result))
    except HTTPError as exc:
        return dict(status=exc.code,error="HTTPError")
    except (OSError,URLError,ValueError) as exc:
        return dict(status=None,error=type(exc).__name__)


def sample_summary():
    p=OUT/"校轨与成交大单源实测.json"
    if not p.exists():
        return None
    summary=json.loads(p.read_text())
    tick=summary["api"]["market_tick_today"]
    end=datetime.fromisoformat(" ".join(tick["last_timestamp"])).replace(tzinfo=SH)
    received=datetime.fromisoformat(tick["at"])
    return dict(capture_file=p.name,received_at=tick["at"],code=summary["turnover_top10"][0],
                response_rows=tick["rows"],fields=tick["fields"],direction_values=tick["directions"],
                last_listed_trade_at=end.isoformat(),last_listed_age_seconds=round((received-end).total_seconds(),3),
                measured_net_yuan=tick["pulse"]["net"],authenticated_remote_calls=tick["remoteCalls"],
                raw_payload_retained=False,
                limitation="人工探针只留回包摘要。首末行不能证明包内最大时点。原版探针缺原生分钟时提前返回，trades=0不能证明三分钟无成交。")


async def inspect(day,start,stop,path,production_since=None):
    now=datetime.now(SH)
    if start>stop:
        return {"status":"pending","checked_at":now,"start":start,"asof":stop,"reason":"尚未到本次核验窗口"}
    params=dict(day=day,day_iso=day.isoformat(),start=start,stop=stop)
    async with engine.begin() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await db.execute(text("SET LOCAL statement_timeout='12s'"))
        async def rows(query):
            return [dict(r) for r in (await db.execute(text(query),params)).mappings()]
        versions=await rows("""SELECT source_api, CASE WHEN evidence_id IS NULL THEN 'gateway_native' ELSE 'stored_receipt' END AS route,
             count(*) AS written_revisions,count(distinct code) AS symbols,count(distinct(code,minute)) AS symbol_minutes,
             count(distinct(code,observed_at)) AS receipts_with_new_rows,
             count(*) FILTER(WHERE volume_lots IS NOT NULL AND amount IS NOT NULL) AS verified_amount_volume,
             min(observed_at) AS first_receipt_at,max(observed_at) AS last_receipt_at,max(minute) AS latest_minute
             FROM wb_market_minute_calibration WHERE trade_date=:day AND observed_at BETWEEN :start AND :stop
             GROUP BY 1,2 ORDER BY 1,2""")
        pulses=await rows("""SELECT quality,reason,count(*) AS receipts,count(distinct code) AS symbols,
             min(observed_at) AS first_receipt_at,max(observed_at) AS last_receipt_at,max(source_at) AS last_source_at,
             count(*) FILTER(WHERE net IS NOT NULL) AS numeric_net,
             count(*) FILTER(WHERE quality<>'verified' AND net IS NOT NULL) AS unverified_numeric_net
             FROM wb_tick_pulse WHERE trade_date=:day AND observed_at BETWEEN :start AND :stop GROUP BY 1,2 ORDER BY 1,2""")
        latest=await rows("""SELECT DISTINCT ON(code) code,at AS window_end,observed_at,source_at,
             quality,reason,trades,big_buy,big_sell,net FROM wb_tick_pulse WHERE trade_date=:day
             AND observed_at BETWEEN :start AND :stop ORDER BY code,observed_at DESC""")
        gaps=await rows("""SELECT dataset,reason,count(*) AS unique_open_gaps,min(last_try) AS first_try,
             max(last_try) AS latest_try FROM data_gaps WHERE dataset IN ('calibration_1m','tick_pulse','market_snapshot_all')
             AND last_try BETWEEN :start AND :stop GROUP BY 1,2 ORDER BY 1,3 DESC""")
        snapshots=await rows("""SELECT status,CASE WHEN status='error' THEN payload->>'error_code' END AS code,
             count(*) AS archived_receipts,max(fetched_at) AS latest_at FROM wb_evidence_history
             WHERE trade_date=:day_iso AND api='market_snapshot_all' AND fetched_at BETWEEN :start AND :stop
             GROUP BY 1,2 ORDER BY 1,2""")
    opening=await asyncio.to_thread(local_get,"gateway-opening-budget?day="+day.isoformat())
    chart=await asyncio.to_thread(local_get,"chart-feed-status")
    data=(chart.get("data") or {}).get("gateway") or {}
    gateway={k:data[k] for k in ("remoteCalls","errors","cacheHits","safeRequestsPerMinute") if k in data}
    return dict(checked_at=now,start=start,asof=stop,snapshot_receipts=snapshots,calibration_revisions=versions,
                tick_pulse_receipts=pulses,latest_tick_by_stock=latest,open_gaps=gaps,
                market_sample_coverage=await latest_coverage(day.isoformat(),now=stop),
                transport_meter=meter(path,start,stop,production_since),opening_budget=opening,
                gateway_process_totals=dict(http_status=chart.get("status"),counters=gateway),
                historical_probe=sample_summary(),
                semantics="原包重放与直接网关分钟分列。相同分钟的未变更回包不会新增版本。缺口按键去重，补齐后可消失；不能用缺口数代替失败次数。网关计数为真实HTTP启动，时段只精确到自然分钟。")


def encode(value):
    if isinstance(value,datetime):
        return value.astimezone(SH).isoformat()
    return str(value)


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--day",type=date.fromisoformat,default=datetime.now(SH).date())
    ap.add_argument("--since",type=time.fromisoformat,required=True,help="Shanghai HH:MM (minute inclusive)")
    ap.add_argument("--until",type=time.fromisoformat,help="Shanghai HH:MM (complete minute inclusive); default now")
    ap.add_argument("--output",type=Path)
    ap.add_argument("--deployed-at",type=datetime.fromisoformat,help="verified production meter deployment time with UTC offset")
    ap.add_argument("--meter",type=Path,default=Path(os.environ.get("GUANMAI_STATE",Path.home()/".local/share/guanmai/postgres"))/"gateway_budget.sqlite3")
    a=ap.parse_args()
    if a.deployed_at is not None and a.deployed_at.tzinfo is None:
        ap.error("--deployed-at must include a timezone offset")
    if a.since.second or a.since.microsecond or a.until and (a.until.second or a.until.microsecond):
        ap.error("supply minute-aligned times")
    now=datetime.now(SH)
    stop=datetime.combine(a.day,a.until or time(23,59),SH).replace(second=59,microsecond=999999)
    start=datetime.combine(a.day,a.since,SH)
    report=asyncio.run(inspect(a.day,start,min(now,stop),a.meter,a.deployed_at))
    target=a.output or OUT/f"校轨逐笔盘中被动核验-{a.day}-{a.since.strftime('%H%M')}.json"
    target.parent.mkdir(parents=True,exist_ok=True)
    tmp=target.with_suffix(".tmp")
    tmp.write_text(json.dumps(report,ensure_ascii=False,default=encode,indent=2))
    tmp.replace(target)
    print(json.dumps({k:report.get(k) for k in ("checked_at","start","asof","calibration_revisions","tick_pulse_receipts","open_gaps","market_sample_coverage")}|
                     dict(starts=(report.get("transport_meter") or {}).get("total_starts"),output=str(target)),
                     ensure_ascii=False,default=encode))
