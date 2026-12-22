"""Resume audited nightly imports. Run from the repository .venv; defaults to a read-only plan."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time, timedelta
import fcntl
import gzip
import hashlib
import json
from itertools import islice
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
if __name__ == "__main__":
    # Same deployment config/socket as deploy/serve.py, without starting a database or web server.
    from dotenv import load_dotenv
    load_dotenv(Path(os.environ.get("GUANMAI_CONFIG", Path.home()/".config/guanmai/runtime.env")))
    state_root = Path(os.environ.get("GUANMAI_STATE", Path.home()/".local/share/guanmai/postgres"))
    os.environ.setdefault("PG_HOST", str(state_root/"socket"))
    os.environ.setdefault("PG_PORT", "55440")
    os.environ.setdefault("PG_DATABASE", "postgres")
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
import pyarrow.parquet as pq
from app.database import engine
from app.liangmai.client import liangmai
from app.liangmai.parsing import records
from app.services import daily_warehouse as daily
from app.services import history_repair as repair
from app.services.market_session import stored_calendar, session_state
from app.services.data_evidence import SH


def read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def exchange_open(now, calendar):
    # Night work yields before pre-open and throughout lunch. Unknown dates fail closed.
    state = session_state(now.date().isoformat(), calendar)["state"]
    return state == "unknown" or state == "open" and "09:00" <= now.strftime("%H:%M") < "15:35"


async def night_fetch(fetch, dataset, params, calendar, now=None):
    # Includes time waiting for the shared lock/bucket. A queued request cannot leak into pre-open.
    stamp = now or datetime.now(SH)
    if exchange_open(stamp, calendar):
        raise asyncio.TimeoutError
    next_starts = [datetime.combine(date.fromisoformat(d),time(9),SH) for d in calendar
                   if d>=stamp.date().isoformat() and date.fromisoformat(d).weekday()<5]
    deadline = min((at for at in next_starts if at > stamp), default=None)
    # If the local calendar ends here, require verification before crossing midnight.
    if not deadline:
        deadline = datetime.combine(stamp.date()+timedelta(days=1),time.min,SH)
    return await asyncio.wait_for(fetch(dataset,params),timeout=(deadline-stamp).total_seconds())


def listed_codes(payload):
    return {str(r["dm"]).split(".")[0] for r in records(payload)
            if re.fullmatch(r"(?:00|30|60|68|43|83|87|88|92)\d{4}\.(?:SH|SZ|BJ)",str(r.get("dm") or "").upper())}


async def dated_directory(day):
    async with engine.connect() as conn:
        row = (await conn.execute(text("""SELECT trade_date,payload FROM wb_evidence
            WHERE api='basic_stock_list' AND status IN ('ready','local') AND trade_date<=:day
            ORDER BY trade_date DESC LIMIT 1"""), {"day": day})).first()
    if not row or not (codes := listed_codes(row.payload)):
        raise ValueError(f"local A-share directory unavailable through {day}")
    return row.trade_date, codes


async def directory(end):
    return (await dated_directory(end))[1]


async def window_directory(start,end):
    """Use dated membership, including stocks which disappeared within the interval."""
    async with engine.connect() as conn:
        result = await conn.execute(text("""
            WITH boundary AS (
                SELECT max(trade_date) AS day FROM wb_evidence
                WHERE api='basic_stock_list' AND status IN ('ready','local') AND trade_date<=:start
            ), rosters AS (
                SELECT trade_date, CASE WHEN jsonb_typeof(payload)='array' THEN payload
                       WHEN jsonb_typeof(payload->'list')='array' THEN payload->'list'
                       WHEN jsonb_typeof(payload->'items')='array' THEN payload->'items'
                       WHEN jsonb_typeof(payload->'todayList')='array' THEN payload->'todayList'
                       ELSE '[]'::jsonb END AS items
                FROM wb_evidence WHERE api='basic_stock_list' AND status IN ('ready','local')
                  AND trade_date BETWEEN coalesce((SELECT day FROM boundary),:start) AND :end
            )
            SELECT min(trade_date),max(trade_date),split_part(upper(item->>'dm'),'.',1) AS code
            FROM rosters CROSS JOIN LATERAL jsonb_array_elements(items) item
            WHERE upper(item->>'dm') ~ '^(00|30|60|68|43|83|87|88|92)[0-9]{4}[.](SH|SZ|BJ)$'
            GROUP BY 3"""),dict(start=start,end=end))
        entries=result.all()
    if not entries:
        raise ValueError(f"local A-share directory unavailable for {start}..{end}")
    return min(r[0] for r in entries),max(r[1] for r in entries),{r[2] for r in entries}


def gap_identity(key):
    dataset,start,end,code=key
    market=('SH' if code.startswith(('60','68')) else 'SZ' if code.startswith(('00','30'))
            else 'BJ' if code.startswith(('43','83','87','88','92')) else 'unknown')
    return json.dumps(dict(job='directory_check',code=code,market=market,start=start,end=end,
                           dataset=dataset),sort_keys=True)


async def directory_gap(key, reason=None):
    async with engine.begin() as conn:
        identifier=gap_identity(key)
        if reason is None:
            await conn.execute(text("DELETE FROM data_gaps WHERE dataset='basic_stock_list' AND key=:key"),
                               dict(key=identifier))
        else:
            # A date-less upstream directory cannot establish earlier membership.
            # Only a dated roster can resolve this gap; don't auto-submit a chart job.
            await conn.execute(text("""INSERT INTO data_gaps(dataset,key,reason,backfillable,next_retry)
                VALUES ('basic_stock_list',:key,:reason,false,NULL) ON CONFLICT(dataset,key)
                DO UPDATE SET reason=EXCLUDED.reason,last_try=now(),backfillable=false,next_retry=NULL"""),
                dict(key=identifier,reason=reason))


async def mark_unknown(jobs,key,first,last):
    row=jobs.execute("SELECT status,attempts,received,rows FROM jobs WHERE dataset=? AND start=? AND end=? AND code=?",key).fetchone()
    if row and row['status'] in ('complete','not_applicable'):
        return
    reason=f'unknown_symbol: {key[3]} absent from A-share rosters {first}..{last} for {key[1]}..{key[2]}; membership unverified'
    await directory_gap(key,reason)
    note(jobs,key,'unknown_symbol',row['attempts'] if row else 0,received=row['received'] if row else '',
         rows=row['rows'] if row else 0,reason=reason)


def queue_order(codes, priority):
    """One queue and one durable job per symbol, including the two earlier probes."""
    def key(code):
        board = 0 if code.startswith("30") else 1 if code.startswith(("002","003")) else 2
        return (code not in priority, board, code)
    return sorted(codes, key=key)


async def daily_priority(codes, sessions, calendar, end, now):
    from app.chart_feed.local_daily import local_daily
    from app.services.quote_calibrate import candidates

    anchor = date.fromisoformat(end)
    asof = min(now, datetime.combine(anchor, time(15), SH))
    last_closed = [d for d in sessions if d < asof.date().isoformat() or asof.time() >= time(15)]
    if not last_closed:
        return dict(target=None, pool=0, holdings=[], gaps={}, unavailable=[])
    target = last_closed[-1]
    previous = max((d for d in calendar if d < end),default=None)
    pool,_ = await candidates(asof,previous)
    async with engine.connect() as conn:
        holdings = (await conn.execute(text("""
            SELECT DISTINCT p->>'code' FROM wb_sim_account
            CROSS JOIN LATERAL jsonb_array_elements(state->'positions') p
            WHERE id=1 AND coalesce(p->>'buy_day', left(p->>'bought_at',10)) <= :day
              AND (nullif(p->>'closed_at','') IS NULL OR CAST(p->>'closed_at' AS timestamptz) > :at)
              AND (nullif(p->>'bought_at','') IS NULL OR CAST(p->>'bought_at' AS timestamptz) <= :at)
        """),dict(day=end,at=asof))).scalars().all()
    eligible = sorted(codes.intersection([*pool,*holdings]))
    target_clock = datetime.combine(date.fromisoformat(target),time(15,1),SH)
    gaps = {}
    unavailable = []
    for code in eligible:
        try:
            view = await local_daily(code,target,'day','latest',target_clock)
        except (OSError,ValueError,DBAPIError,sqlite3.Error):
            unavailable.append(code)
            continue
        if not view:
            gaps[code] = [target]
            continue
        missing_days = set(view.get('gaps',{}).get('missing_days',()))
        eligible_gaps = sorted(missing_days.intersection(last_closed))
        if eligible_gaps:
            gaps[code] = eligible_gaps
    return dict(target=target, pool=len(pool), holdings=sorted(set(holdings)&codes),
                gaps=gaps, unavailable=unavailable)


def journal(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS jobs(dataset TEXT,start TEXT,end TEXT,code TEXT,
               status TEXT,attempts INTEGER,retry_at TEXT,received TEXT,rows INTEGER,reason TEXT,
               PRIMARY KEY(dataset,start,end,code))""")
    return db


def note(db, key, status, attempts, retry_at="", received="", rows=0, reason=""):
    with db:
        db.execute("INSERT OR REPLACE INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (*key, status, attempts, retry_at, received, rows, reason))


def day_amount(db, code, day):
    row = db.execute("""SELECT json_extract(j.value,'$.a') FROM series s,json_each(s.payload) j
                        WHERE s.code=? AND json_extract(j.value,'$.t')=?""", (code, day)).fetchone()
    return row[0] if row else None


async def record_exhausted(key, reason):
    dataset,start,end,code=key
    # A nightly import owns this job. NULL next_retry preserves the two-retry ceiling
    # across restarts and prevents the general page-gap worker from claiming it.
    identifier=json.dumps(dict(job="history_repair",code=code,start=start,end=end),sort_keys=True)
    async with engine.begin() as conn:
        await conn.execute(text("""INSERT INTO data_gaps (dataset,key,reason,backfillable,next_retry)
            VALUES (:dataset,:key,:reason,true,NULL) ON CONFLICT (dataset,key)
            DO UPDATE SET reason=excluded.reason,last_try=now(),next_retry=NULL"""),
            dict(dataset=dataset,key=identifier,reason=reason))


def publish_fives(fragment, day, code):
    from app.services.period_sources import historical_fives
    from app.chart_feed.models import BarBatch
    from app.chart_feed.store import ParquetStore
    file=pq.ParquetFile(fragment)
    records=file.read().to_pylist()
    if not records:
        return 0
    stamp=max(r['observed_at'] for r in records)
    bars=historical_fives(code,day,records,stamp.astimezone(SH))
    rows=[dict(code=code,date=day,time=b['t'],frequency='5m',source=b['source'],open=b['o'],high=b['h'],
               low=b['l'],close=b['c'],volume_lots=b.get('v'),amount_yuan=b.get('a')) for b in bars.values()]
    return ParquetStore().upsert(BarBatch(code,'5m',rows,{'observed_at':stamp.isoformat()}),missing_only=True)


async def run_one(progress, warehouse, root, sessions, key, fetch, retry=False, now=None, refetch=False, managed=False,
                  *, allow_ipo=True, verify_exhausted_ipo=False):
    """A durable raw receipt replays before any retry (including termination mid-apply)."""
    now = now or datetime.now(SH)
    dataset, start, end, code = key
    job = progress.execute("SELECT * FROM jobs WHERE dataset=? AND start=? AND end=? AND code=?", key).fetchone()
    if job and job["status"]=='unknown_symbol':
        await directory_gap(key)  # The caller revalidated membership in this exact requested window.
    attempts = job["attempts"] if job else 0
    fragment = root / "fragments" / end / f"{code}.parquet"
    lost_fragment = job and dataset == repair.TICKS and job["rows"] > 0 and not fragment.exists()
    async def exhaust(reason, n=0):
        await record_exhausted(key, reason)
        note(progress,key,"exhausted",attempts,received=now.isoformat(),rows=n,reason=reason)

    async def verify_ipo(source_api, full_code, wire_calls):
        async def lookup(name, params):
            nonlocal wire_calls
            wire_calls += 1
            return await fetch(name, params)
        proof = await daily.verify_failed_ipo(full_code,start,end,sessions,source_api,lookup)
        if proof:
            if job and job['status']=='exhausted':
                identifier=json.dumps(dict(job='history_repair',code=code,start=start,end=end),sort_keys=True)
                async with engine.begin() as conn:
                    await conn.execute(text("DELETE FROM data_gaps WHERE dataset=:ds AND key=:k"),
                                       {"ds":dataset,"k":identifier})
            note(progress,key,'not_applicable',attempts,received=datetime.now(SH).isoformat(),
                 reason='gateway 500; pre-listing verified by instrument and IPO calendar')
        return bool(proof), wire_calls

    if job and job["status"]=="exhausted" and not (retry or lost_fragment):
        # A targeted --refetch-incomplete may collect just the two identity
        # receipts. Never spend another daily-bar attempt, nor reopen a whole batch.
        if (managed and refetch and allow_ipo and verify_exhausted_ipo and dataset==repair.DAILY
                and job['reason']=='gateway 500'):
            full_code = repair.daily_params(warehouse,code,start,end)['full_code']
            api = 'market_bj_kline' if full_code.endswith('.BJ') else dataset
            verified, calls = await verify_ipo(api,full_code,0)
            return ('not_applicable' if verified else 'skipped'),calls
        return "skipped",0
    if not lost_fragment and job and (
        job["status"] in ("complete", "not_applicable")
        or job["status"] in ("partial", "invalid") and not (retry or refetch)
        or not retry and job["retry_at"] > now.isoformat()
    ):
        return "skipped", 0
    if dataset == repair.DAILY and not job:
        old = warehouse.execute("SELECT payload FROM series WHERE code=? AND adjustment='f'",(code,)).fetchone()
        if old:
            saved = json.loads(old[0])
            if daily.inspect(saved,sessions,start,end)["status"] == "complete":
                state,_,reason=repair.merge_daily(warehouse,code,sessions,start,end,saved,now.isoformat())
                note(progress,key,state,0,received=now.isoformat(),reason=reason)
                return "local", 0
    base = root / "raw" / dataset / f"{start}_{end}" / code
    raw = base / f"{max(attempts, 1):03}.json.gz"
    if (retry or lost_fragment) and not raw.exists():
        # The last wire attempt might have failed after an earlier valid, durable receipt.
        receipts=sorted(base.glob("*.json.gz"),reverse=True)
        if receipts:
            raw=receipts[0]
    if retry and not raw.exists():
        return "no_local_receipt",0
    replay_vintage = (dataset==repair.DAILY and job and job["reason"]=="qfq overlap absent or prices changed; original series preserved"
                      and job["status"]=="retry")
    if raw.exists() and (replay_vintage or retry or lost_fragment or not job or job["status"] == "pending" or not refetch and job["status"] in ("partial","invalid")):
        reused = True
    else:
        if managed and attempts>=3:
            await exhaust(job["reason"] or "three attempts exhausted", job["rows"] or 0)
            return "exhausted",0
        attempts += 1
        raw = base / f"{attempts:03}.json.gz"
        reused = False
        note(progress,key,"pending",attempts,received=job["received"] if job else "",rows=job["rows"] if job else 0)
    if not reused:
        params = (repair.daily_params(warehouse, code, start, end) if dataset == repair.DAILY
                  else dict(ts_code=code, trade_date=end))
        source_api = ("market_bj_kline" if dataset == repair.DAILY
                      and params["full_code"].endswith(".BJ") else dataset)
        try:
            response = await fetch(source_api, params)
        except (OSError, asyncio.TimeoutError) as exc:
            response = {"ok":False,"code":type(exc).__name__}
        received = datetime.now(SH)
        if not response.get("ok"):
            code_error = str(response.get("code", "unknown"))
            circuit = code_error.lower() in {"401","403","token_missing","unauthorized","forbidden","429","60036","rate_limited"}
            transport=code_error.lower() in {"500","502","503","504","network_error","deadline_exceeded","timeouterror","oserror"}
            if managed and attempts>=3 and not circuit:
                calls = 1
                if (dataset==repair.DAILY and allow_ipo and code_error=='500'
                        and not (response.get('_meta') or {}).get('retryAfterSeconds')):
                    verified, calls = await verify_ipo(source_api,params['full_code'],calls)
                    if verified:
                        return 'not_applicable',calls
                await exhaust("gateway "+code_error, (job["rows"] or 0) if job else 0)
                return ("exhausted_transport" if transport else "exhausted"),calls
            delay = max(min(3600, 300 * 2 ** min(attempts-1, 4)),
                        int((response.get("_meta") or {}).get("retryAfterSeconds") or 0))
            note(progress, key, "retry", attempts-int(circuit), (received + timedelta(seconds=delay)).isoformat(),
                 received=job["received"] if job else "", rows=job["rows"] if job else 0,
                 reason="gateway " + code_error)
            if code_error.lower()=="invalid_request":
                return "blocked_contract",1
            if code_error.lower() in {"401","403","token_missing","unauthorized","forbidden"}:
                return "paused_auth", 1
            if code_error.lower() in {"429","60036","rate_limited"}:
                return "paused_rate", 1
            return ("retry" if transport else "retry_local"), 1
        packet = dict(dataset=dataset, source_api=source_api, params=params, received_at=received.isoformat(), data=response.get("data"))
        with repair.atomic_file(raw) as tmp, gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(packet, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    else:
        with gzip.open(raw, "rt", encoding="utf-8") as f:
            packet = json.load(f)
        received = datetime.fromisoformat(packet["received_at"])
    raw_symbol = packet["params"].get("full_code") or packet["params"].get("ts_code")
    request_end = packet["params"].get("trade_date") or packet["params"].get("et")
    if (packet.get("dataset") != dataset or raw_symbol.split(".")[0] != code or
        request_end.replace("-", "") != end.replace("-", "") or received.tzinfo is None):
        raise ValueError("raw receipt key/timestamp mismatch")
    try:
        if dataset == repair.DAILY:
            state, count, reason = repair.merge_daily(warehouse, code, sessions, start, end, packet["data"], received.isoformat(),
                allow_separate_window=packet["params"].get("cq")=="f" and packet["params"].get("interval")=="d",
                source_api=packet.get("source_api",dataset))
            if state == "empty":
                state = "partial"
        else:
            bars = repair.tick_rows(code, end, packet["data"], received, day_amount(warehouse, code, end))
            if fragment.exists():
                previous = pq.ParquetFile(fragment).read()
                if not set(previous["minute"].to_pylist()) <= {bar["minute"] for bar in bars}:
                    raise ValueError("shorter retry would discard existing minutes")
                if previous["quality"][0].as_py() == "verified" and bars[0]["quality"] != "verified":
                    raise ValueError("retry would downgrade verified units")
            repair.write_fragment(fragment, bars)
            count = len(bars)
            state = "complete" if bars[0]["quality"] == "verified" else "partial"
            reason = "" if state == "complete" else "daily amount/volume units or full-day coverage unverified"
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        state, count, reason = "invalid", 0, str(exc)[:250]
        if dataset == repair.DAILY:
            with warehouse:
                warehouse.execute("""INSERT INTO checks VALUES(?,?,?,?,?,?) ON CONFLICT(start,end,code)
                    DO UPDATE SET status=excluded.status,detail=excluded.detail,checked_at=excluded.checked_at
                    WHERE checks.status NOT IN ('complete','not_applicable')""",
                    (start,end,code,state,json.dumps(dict(reason=reason)),received.isoformat()))
    if managed and dataset==repair.TICKS and count:
        publish_fives(fragment,end,code)
    if retry and managed and state in ("partial","invalid") and job and job["status"] in ("exhausted","retry"):
        # A local recheck consumes no attempt and cannot push a pending vendor retry back.
        return "unchanged_"+job["status"],0
    if managed and job and job["status"]=="exhausted" and state in ("complete","not_applicable"):
        identifier=json.dumps(dict(job="history_repair",code=code,start=start,end=end),sort_keys=True)
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM data_gaps WHERE dataset=:ds AND key=:k"),{"ds":dataset,"k":identifier})
    if managed and state in ("partial","invalid"):
        if replay_vintage and reused:
            reason="local vintage is incomplete; retry provider: "+reason
        if attempts>=3:
            await exhaust(reason, count)
            return "exhausted",int(not reused)
        note(progress,key,"retry",attempts,(now+timedelta(minutes=5*attempts)).isoformat(),
             received=received.isoformat(),rows=count,reason=reason)
        return "retry_incomplete",int(not reused)
    note(progress, key, state, max(attempts, 1), received=received.isoformat(), rows=count, reason=reason)
    return state, int(not reused)


def summarize(root, minutes_root, days, dataset, start, end, codes):
    report = dict(dataset=dataset,start=start,end=end,scope=len(codes),sessions=days,progress={},minutes={})
    if (root/"progress.sqlite3").is_file():
        with closing(read_only(root/"progress.sqlite3")) as db:
            scope_sql=("dataset=? AND start=? AND end=?" if dataset==repair.DAILY else
                       "dataset=? AND start=end AND start>=? AND end<=?")
            selected=[(c,st,due) for c,st,due in db.execute(
                f"SELECT code,status,retry_at FROM jobs WHERE {scope_sql}", (dataset,start,end)) if c in codes]
            report["progress"] = Counter(st for _,st,_ in selected)
            report["due_after"] = min((due for _,_,due in selected if due), default=None)
    expected_jobs = len(codes) * (1 if dataset == repair.DAILY else len(days))
    report["pending_jobs"] = max(0, expected_jobs - sum(v for k,v in report["progress"].items()
                                                         if k in ("complete","not_applicable","exhausted")))
    report["processed_all"] = report["pending_jobs"] == 0
    if dataset == repair.DAILY:
        with closing(read_only(daily.ROOT/"daily_unified.sqlite3")) as db:
            rows = db.execute("""
                WITH scope(code) AS (SELECT value FROM json_each(?)),
                revisions AS (
                    SELECT code, json_extract(payload,'$[#-1].t') AS last_day
                    FROM series WHERE adjustment='f' AND code IN scope
                    UNION ALL
                    SELECT code, json_extract(payload,'$[#-1].t')
                    FROM series_windows WHERE code IN scope
                )
                SELECT code, max(last_day) FROM revisions GROUP BY code
            """, (json.dumps(sorted(codes)),))
            count=Counter(last >= end for code,last in rows if last)
            checks=Counter(status for code,status in db.execute(
                "SELECT code,status FROM checks WHERE start=? AND end=?", (start,end)) if code in codes)
            report.update(series_at_end=count[True],checks=checks,
                          complete_pct=round(100*checks["complete"]/len(codes),2))
    else:
        for d in days:
            verified = 0
            path=minutes_root/"ticks"/d/"minute.parquet"
            if path.exists():
                file=pq.ParquetFile(path)
                # Published format uses a row group per stock; the footer contains cheap exact group stats.
                q = file.schema_arrow.get_field_index("quality")
                order=file.schema_arrow.get_field_index("order_exact")
                minute=file.schema_arrow.get_field_index("minute")
                symbols,rows,verified_rows,exact_rows,verified_exact=0,0,0,0,0
                first,last=None,None
                for i in range(file.num_row_groups):
                    group=file.metadata.row_group(i)
                    stats=group.column(0).statistics
                    if stats is None or stats.min not in codes:
                        continue
                    symbols+=1
                    rows+=group.num_rows
                    quality=group.column(q).statistics
                    is_verified=quality is not None and quality.min==quality.max=="verified"
                    order_stats=group.column(order).statistics
                    if order_stats and order_stats.min==order_stats.max:
                        ordered=group.num_rows if order_stats.min else 0
                    else:
                        ordered=sum(file.read_row_group(i,columns=["order_exact"])["order_exact"].to_pylist())
                    exact_rows+=ordered
                    if is_verified:
                        verified+=1
                        verified_rows+=group.num_rows
                        verified_exact+=ordered
                        interval=group.column(minute).statistics
                        if interval and interval.has_min_max:
                            left,right=interval.min.astimezone(SH),interval.max.astimezone(SH)
                            first=left if first is None else min(first,left)
                            last=right if last is None else max(last,right)
                report["minutes"][d]=dict(symbols=symbols,rows=rows,verified_symbols=verified,verified_rows=verified_rows,
                    order_exact_rows=exact_rows,verified_order_exact_rows=verified_exact,
                    verified_first_minute=first.isoformat() if first else None,verified_last_minute=last.isoformat() if last else None,
                    bytes=path.stat().st_size)
            else:
                report["minutes"][d]=dict(symbols=0,rows=0,verified_symbols=0,verified_rows=0,order_exact_rows=0,
                    verified_order_exact_rows=0,verified_first_minute=None,verified_last_minute=None,bytes=0)
        report.update(session_minute_cap=257,continuous_minute_cap=242,unique_rows_per_day_ceiling=len(codes)*257,
                      sparse_minutes="仅实际有逐笔成交的分钟；全日成交额核验相对误差≤0.01%或1元，空分钟不推定为停牌或无成交。")
    report["target_met"] = (report["processed_all"] and report["series_at_end"] == len(codes) and len(codes)>=5500 and report["complete_pct"] >= 98
                            if dataset == repair.DAILY else report["processed_all"] and
                            all(v["verified_symbols"] >= 4000 and v["rows"] >= 2000000 for v in report["minutes"].values()))
    return report


NIGHT_WORKERS = 5


async def run_batch(codes,work):
    """Wait for every admitted stock. SQLite transactions never span these awaits."""
    if not 0 < len(codes) <= NIGHT_WORKERS:
        raise ValueError("invalid nightly group size")
    replies = await asyncio.gather(*(work(code) for code in codes),return_exceptions=True)
    for reply in replies:
        if isinstance(reply,BaseException):
            raise reply
    return zip(codes,replies)


async def main(args):
    calendar = await stored_calendar()
    start,end = args.start,args.end
    days = sorted({d for d in calendar if start<=d<=end and date.fromisoformat(d).weekday()<5})
    now=datetime.now(SH)
    if not days or end != days[-1] or end>now.date().isoformat() or (end==now.date().isoformat() and args.run and now.time()<time(15,35)):
        raise ValueError("range must end on a confirmed, completed exchange session")
    if args.expected_sessions and len(days)!=args.expected_sessions:
        raise ValueError("local exchange calendar does not match requested session count")
    first_roster,last_roster,listed = await window_directory(start,end)
    codes=set(args.codes.split(",")) if args.codes else listed
    if any(not re.fullmatch(r"[0-9]{6}",c) for c in codes):
        raise ValueError("codes must be six-digit A-share identifiers")
    unknown=codes-listed
    priority_info = None
    if getattr(args, "prioritize_candidates", False) and args.dataset=="daily" and not args.codes:
        try:
            priority_info = await daily_priority(codes,days,calendar,end,now)
        except (OSError,ValueError,DBAPIError,sqlite3.Error) as exc:
            # Optional candidate evidence must not block the rest of the market.
            priority_info = dict(gaps={}, unavailable_reason=type(exc).__name__)
    ordered = queue_order(codes-unknown, set((priority_info or {}).get('gaps', {})))
    root=Path(os.environ.get("GUANMAI_HISTORY_REPAIR_ROOT",daily.ROOT/"history_repair"))
    minute_root=Path(os.environ.get("GUANMAI_MARKET_MINUTE_ROOT",daily.ROOT/"minutes_market"))
    dataset=repair.DAILY if args.dataset=="daily" else repair.TICKS
    plan=summarize(root,minute_root,days,dataset,start,end,codes)
    expected=len(codes)*(1 if dataset==repair.DAILY else len(days))
    plan.update(roster_first=first_roster,roster_last=last_roster,unknown_symbols=sorted(unknown),first_pass_jobs=expected, maximum_stock_attempts_with_retries=3*expected, max_parallel_jobs=NIGHT_WORKERS,
                free_bytes=shutil.disk_usage(daily.ROOT).free, reserve_bytes=args.reserve_gib*1024**3)
    if priority_info is not None:
        plan['priority'] = priority_info
        plan['queue_first'] = ordered[:len(priority_info['gaps'])+3]
        plan['read_only'] = not args.run
    print(json.dumps(plan, ensure_ascii=False),flush=True)
    if not args.run:
        return
    if exchange_open(datetime.now(SH),calendar):
        raise SystemExit("paused: trading or calendar unknown")
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (root/"night.lock").open("a") as lock, closing(journal(root/"progress.sqlite3")) as jobs, closing(daily.connect()) as wh:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        from app.datahub.backfill import fetch_history
        await liangmai.connect()
        actual_upstream_calls=0
        unknown_attempts=0
        async def metadata(api,params):
            # Same quota and night deadline as historical requests. Do not
            # broaden the history API allowlist to include undated metadata.
            from app.liangmai.bucket import history_lane
            token=history_lane.set('daily')
            try:
                return await liangmai.chart_request(api,params,timeout=15,on_attempt=None)
            finally:
                history_lane.reset(token)

        async def fetch(dataset, params):
            nonlocal actual_upstream_calls,unknown_attempts
            try:
                loader = metadata if dataset in ('basic_stock_instrument','basic_ipo_calendar') else fetch_history
                result=await night_fetch(loader,dataset,params,calendar)
            except (OSError,asyncio.TimeoutError):
                unknown_attempts+=1
                raise
            measured=(result.get("_meta") or {}).get("remoteCalls")
            if isinstance(measured,int):
                actual_upstream_calls+=measured
            else:
                unknown_attempts+=1
            return result
        calls,states=0,Counter()
        errors=0
        stop="finished"
        next_attempt=None
        try:
            targets=[(start,end)] if dataset==repair.DAILY else [(d,d) for d in reversed(days)]
            for a,b in targets:
                absent=unknown if dataset==repair.DAILY else codes-await directory(b)
                selected_order=ordered if dataset==repair.DAILY else queue_order(codes-absent,set())
                for code in sorted(absent):
                    await mark_unknown(jobs,(dataset,a,b,code),first_roster,last_roster)
                    states['unknown_symbol']+=1
                directory_path=root/"fragments"/b
                dayfile=minute_root/"ticks"/b/"minute.parquet"
                try:
                    completed=set()
                    if not (args.recheck or args.refetch_incomplete):
                        for code,status,n in jobs.execute("""SELECT code,status,rows FROM jobs WHERE dataset=?
                                 AND start=? AND end=? AND status IN ('complete','not_applicable','exhausted')""",
                                 (dataset,a,b)):
                            if dataset==repair.DAILY or not n or (directory_path/f"{code}.parquet").is_file():
                                completed.add(code)
                    pending=(c for c in selected_order if c not in completed)
                    async def work(code):
                        return await run_one(jobs,wh,root,days,(dataset,a,b,code),fetch,args.recheck,
                                             refetch=True,managed=True,allow_ipo=code in ipo_slots,
                                             verify_exhausted_ipo=bool(args.refetch_incomplete and args.codes and len(codes)==1))
                    for first in pending:
                        capacity=min(NIGHT_WORKERS,args.max_requests-calls)
                        if capacity<=0:
                            stop="chunk_limit"
                            return
                        if exchange_open(datetime.now(SH),calendar):
                            stop="trading_window"
                            return
                        paths=[daily.ROOT,root]
                        if minute_root.exists():
                            paths.append(minute_root)
                        if any(shutil.disk_usage(p).free < args.reserve_gib*1024**3 for p in paths):
                            stop="disk_reserve"
                            return
                        group=[first,*islice(pending,capacity-1)]
                        # Reserve two optional metadata requests without exceeding --max-requests.
                        ipo_slots=set(group[:(args.max_requests-calls-len(group))//2])
                        # All HTTP attempts go through fetch_history's shared slots and rate limits.
                        # After an upstream pause, already admitted work drains before the report.
                        for code,(state,attempts) in await run_batch(group,work):
                            calls+=attempts
                            states[state]+=1
                            if attempts and calls%50==0:
                                print(json.dumps(dict(at=b,code=code,calls=calls,status=states)),flush=True)
                            if attempts:
                                errors = errors+1 if state in ("retry","exhausted_transport") else 0
                            if stop=="finished" and (state in ("paused_auth","paused_rate","blocked_contract") or errors>=3):
                                stop="upstream_unavailable" if errors>=3 else state
                                next_attempt=jobs.execute("SELECT retry_at FROM jobs WHERE dataset=? AND start=? AND end=? AND code=?",
                                                          (dataset,a,b,code)).fetchone()[0]
                        if stop!="finished":
                            return
                finally:
                    if dataset==repair.TICKS and directory_path.exists():
                        fragments=list(directory_path.glob("*.parquet"))
                        if fragments and (not dayfile.exists() or any(p.stat().st_mtime_ns>dayfile.stat().st_mtime_ns for p in fragments)):
                            repair.publish_day(dayfile,fragments)
        finally:
            await liangmai.close()
            verification=summarize(root,minute_root,days,dataset,start,end,codes)
            verification.update(roster_first=first_roster,roster_last=last_roster,unknown_symbols=sorted(unknown),
                                run_at=datetime.now(SH).isoformat(),stop=stop,next_attempt=next_attempt,calls=calls,
                                actual_upstream_calls=actual_upstream_calls,unknown_attempts=unknown_attempts,
                                run_status=dict(states))
            if priority_info is not None:
                verification['priority'] = priority_info
            suffix="" if not args.codes else "_"+hashlib.sha256(",".join(sorted(codes)).encode()).hexdigest()[:12]
            report_path=root/"reports"/f"{dataset}_{start}_{end}{suffix}.json"
            with repair.atomic_file(report_path) as temp:
                temp.write_text(json.dumps(verification,ensure_ascii=False,indent=2))
            print(json.dumps(dict(calls=calls,status=states,verification=verification),ensure_ascii=False),flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset",choices=("daily","minutes"))
    parser.add_argument("--start",required=True,type=lambda d:date.fromisoformat(d).isoformat())
    parser.add_argument("--end",required=True,type=lambda d:date.fromisoformat(d).isoformat())
    parser.add_argument("--expected-sessions",type=int)
    parser.add_argument("--prioritize-candidates",action="store_true",
                        help="for a full daily import, put frozen candidates/holdings with verified local gaps first")
    parser.add_argument("--codes",help="comma-separated six-digit codes; default all known A shares")
    parser.add_argument("--run",action="store_true",help="perform writes and upstream calls only outside sessions")
    parser.add_argument("--recheck",action="store_true",help="revalidate partial or invalid durable raw packets locally")
    parser.add_argument("--refetch-incomplete",action="store_true",help="fetch a new dated packet for prior invalid or partial jobs")
    parser.add_argument("--max-requests",type=int,default=1000000)
    parser.add_argument("--reserve-gib",type=float,default=2)
    args=parser.parse_args()
    if args.max_requests<1 or args.reserve_gib<=0:
        parser.error("request limit and free-space reserve must be positive")
    asyncio.run(main(args))
