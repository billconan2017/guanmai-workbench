"""Passive audit of a fixed sample. Only generated reports are written.

.venv/bin/python tools/check_live_sampling.py --day 2026-12-11 --sample sample.json \
    --until 15:02 --out /tmp/sampling
"""
import argparse
from collections import Counter
from contextlib import closing
import csv
from datetime import date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.liangmai.parsing import records
from app.services.data_quality_gate import MINUTE, SH, instant, slots

DELAYS = (0, 15, 30, 120)
WIDTH = 5000


def cutoff_for(day, until, now):
    if not re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", until):
        raise ValueError("--until 必须为上海时间 HH:MM 或 HH:MM:SS")
    cutoff = datetime.combine(day, time.fromisoformat(until), SH)
    if cutoff > now:
        raise ValueError("不能使用未来的实收截止时间")
    return cutoff


def validate_sample(codes):
    if not (isinstance(codes, list) and len(codes) == 100
            and all(isinstance(c, str) and re.fullmatch("[0-9]{6}", c) for c in codes)
            and len(set(codes)) == 100):
        raise ValueError("--sample 需要固定 100 只、互不重复的六位代码字符串")
    return codes


def roster(payload):
    # Same code fields as workbench.code_of without constructing the gateway.
    codes = set()
    for r in records(payload):
        code = str(r.get("code") or r.get("dm") or r.get("c") or r.get("thsCode") or "").split(".")[0]
        if re.fullmatch("[0-9]{6}", code):
            codes.add(code)
    return codes


def in_session(t, day):
    return (instant(day, 9, 30) <= t < instant(day, 11, 30)
            or instant(day, 13) <= t < instant(day, 15))


def attempt_summary(rows, cutoff):
    # A receipt represents one logical attempt, potentially including a fallback.
    status, errors, pending = Counter(), Counter(), 0
    for attempted, received, quality, error, repeats in rows:
        if not attempted or not in_session(attempted, cutoff.date()) or not attempted <= received <= cutoff:
            continue
        status[quality] += 1
        if error:
            errors[error] += 1
        pending += int(repeats is None)
    return dict(total=sum(status.values()), quality=dict(status), error_codes=dict(errors), pending_index=pending)


def first_arrivals(rows, cutoff):
    out = {}
    for code, minute, source, received, quality, packet_quality in rows:
        if quality != "ok" or packet_quality != "ok" or not source <= received <= cutoff:
            continue
        if source.replace(second=0, microsecond=0) != minute or not in_session(minute, cutoff.date()):
            continue
        key = (code, minute)
        out[key] = min(out.get(key, received), received)
    return out


def fraction(n, total):
    return dict(count=n, denominator=total, ratio=round(n / total, 6) if total else None)


def summarize(codes, cutoff, arrivals, stored, market, universe):
    """Only elapsed minutes enter coverage. Only closed buckets enter the CSV."""
    grid = [t for t in slots(cutoff.date()) if t + MINUTE <= cutoff]
    delayed = {lag: Counter() for lag in DELAYS}
    counts, quality, details = Counter(), Counter(), []
    eligible = set(codes) & universe
    for code in codes:
        for i in range(0, len(grid) - 4, 5):
            window = grid[i:i+5]
            end = window[-1] + MINUTE
            seen = {t: arrivals[code, t] for t in window
                    if code in eligible and (code, t) in arrivals and arrivals[code, t] <= cutoff}
            result = dict(code=code, in_roster=int(code in eligible), start=window[0].strftime("%H:%M"),
                          end=end.strftime("%H:%M"), sampled=len(seen), complete=int(len(seen) >= 4),
                          missing=" ".join(t.strftime("%H:%M") for t in window if t not in seen),
                          storage=" ".join(stored.get((code, t), "missing") for t in window),
                          market_5000_minutes=sum(market.get(t, 0) >= WIDTH for t in window) if universe else None)
            for lag in DELAYS:
                deadline = end + timedelta(seconds=lag)
                mature = deadline <= cutoff
                n = sum(at <= deadline for at in seen.values()) if mature else None
                result[f"sampled_{lag}s"] = n
                if mature:
                    delayed[lag]["total"] += 1
                    delayed[lag]["complete"] += int(n >= 4)
            details.append(result)
            counts["complete"] += result["complete"]
        for t in grid:
            level = stored.get((code, t), "missing")
            quality[level] += 1
            if code not in eligible:
                counts["not_in_roster"] += 1
            elif (code, t) in arrivals and arrivals[code, t] <= cutoff:
                counts["sampled"] += 1
            elif market.get(t, 0) >= WIDTH:
                counts["missing_wide"] += 1
            else:
                counts["missing_narrow"] += 1
    return dict(
        elapsed_minutes=len(grid), closed_buckets_per_code=len(grid)//5,
        sampled_minutes=fraction(counts["sampled"], len(grid)*len(codes)),
        complete=fraction(counts["complete"], len(details)),
        complete_by_delay_seconds={str(k): fraction(v["complete"], v["total"]) for k, v in delayed.items()},
        market_minutes_5000=fraction(sum(market.get(t, 0) >= WIDTH for t in grid), len(grid)) if universe else None,
        missing_minutes=dict(market_under_5000=counts["missing_narrow"] if universe else None,
                             market_at_least_5000=counts["missing_wide"] if universe else None,
                             outside_roster=counts["not_in_roster"]),
        storage_quality=dict(quality), outside_roster=sorted(set(codes)-universe)), details


def storage(conn, day, cutoff, universe, codes):
    """Read the dated market data, not candidate calibration or the research K-line warehouse."""
    from app.services.market_minute_archive import archive_path
    path = archive_path(day)
    stored, market = {}, Counter()
    if path.is_file():
        import pyarrow.parquet as pq
        wanted = set(codes)
        for batch in pq.ParquetFile(path).iter_batches(columns=["code", "minute", "source_at", "observed_at", "quality"]):
            for code, minute, source, received, quality in zip(*(col.to_pylist() for col in batch.columns)):
                if not received or received > cutoff or minute >= cutoff:
                    continue
                if code in wanted:
                    stored[code, minute] = quality
                if (code in universe and quality == "ok" and source and source <= received
                        and source.replace(second=0, microsecond=0) == minute):
                    market[minute] += 1
        return stored, market, "minute.parquet"
    with conn.cursor() as cur:
        cur.execute("""SELECT code,minute,quality FROM wb_market_minute
            WHERE trade_date=%s AND code=ANY(%s) AND minute<%s AND observed_at<=%s""",
                    (day, codes, cutoff, cutoff))
        stored = {(code, t): q for code, t, q in cur}
        # Day/minute/code is unique. Match the official gate's warehouse method.
        cur.execute("""SELECT minute,count(*) FROM wb_market_minute
            WHERE trade_date=%s AND code=ANY(%s) AND quality='ok' AND observed_at<=%s
             AND source_at<=observed_at AND minute=date_trunc('minute',source_at)
            GROUP BY minute""", (day, sorted(universe), cutoff))
        market = dict(cur.fetchall())
    return stored, market, "wb_market_minute"


def read_report(conn, codes, cutoff):
    day = cutoff.date()
    with conn.cursor() as cur:
        cur.execute("""SELECT fetched_at,payload FROM wb_evidence_history
            WHERE api='basic_stock_list' AND trade_date=%s AND status IN ('ready','local')
              AND fetched_at<=%s ORDER BY fetched_at DESC,id DESC LIMIT 1""",
                    (str(day), min(cutoff, instant(day, 15))))
        master_at, master = cur.fetchone() or (None, None)
        universe = roster(master)
        cur.execute("""SELECT attempted_at,observed_at,quality,error_code,repeat_count
            FROM wb_feed_receipt WHERE trade_date=%s AND observed_at<=%s""", (day, cutoff))
        attempts = attempt_summary(cur, cutoff)
        cur.execute("""SELECT o.code,o.minute,o.source_at,r.observed_at,o.quality,r.quality
            FROM wb_feed_receipt r JOIN wb_feed_observation o USING(evidence_id)
            WHERE r.trade_date=%s AND o.code=ANY(%s) AND r.observed_at<=%s AND o.source_at<=r.observed_at
              AND r.quality='ok' AND o.quality='ok'""", (day, codes, cutoff))
        arrivals = first_arrivals(cur, cutoff)
    stored, market, store_name = storage(conn, day, cutoff, universe, codes)
    summary, details = summarize(codes, cutoff, arrivals, stored, market, universe)
    return dict(
        version="live-sampling-v2", day=str(day), as_of=cutoff.isoformat(), sample_size=len(codes),
        codes_sha256=hashlib.sha256("\n".join(codes).encode()).hexdigest(),
        roster_count=len(universe), roster_at=master_at.astimezone(SH).isoformat() if master_at else None,
        attempts=attempts, storage=store_name, **summary,
        definition=[
            "按实际收件截止，盘中请求按 attempted_at 计有回执的逻辑轮次，未返回的请求不可见。",
            "与旧版不同，限定截止可见的当日名册，批次与逐股均须 ok。每个源分钟只取最早实收，4/5 达标。",
            "按源时间左闭右开。延迟各档仅计桶结束加相应秒数已到的桶，CSV 未到留空。实收时间不证明数据库已提交。",
            "市场按名册内原始 ok 分钟入仓数计，repeat、backfill 不作采样。名册缺失则覆盖未知。存储只统计当前可查且实收不晚于截止的行，无法还原已被替换的旧值。"
        ]), details


def save(directory, report, rows):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefix = f"sampling-{report['day']}-{datetime.fromisoformat(report['as_of']):%H%M%S}"
    for ext in ("csv", "json"):
        path = directory / f"{prefix}.{ext}"
        with NamedTemporaryFile("w", dir=directory, delete=False, newline="",
                                encoding="utf-8-sig" if ext == "csv" else "utf-8") as f:
            try:
                if ext == "json":
                    json.dump(report, f, ensure_ascii=False, indent=2)
                else:
                    names = ["code", "in_roster", "start", "end", "sampled", "complete", "missing",
                             "storage", "market_5000_minutes", *(f"sampled_{k}s" for k in DELAYS)]
                    writer = csv.DictWriter(f, names)
                    writer.writeheader()
                    writer.writerows(rows)
                f.flush()
                os.replace(f.name, path)
            finally:
                Path(f.name).unlink(missing_ok=True)
    return path


def main():
    from dotenv import load_dotenv
    import psycopg2
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--sample", required=True, type=Path)
    parser.add_argument("--until", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        cutoff = cutoff_for(args.day, args.until, datetime.now(SH))
        codes = validate_sample(json.loads(args.sample.read_text(encoding="utf-8-sig")))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    load_dotenv(Path(os.environ.get("GUANMAI_CONFIG", Path.home()/".config/guanmai/runtime.env")))
    if "GUANMAI_STATE" in os.environ:
        os.environ.setdefault("PG_HOST", str(Path(os.environ["GUANMAI_STATE"]) / "socket"))
    from app.config import get_settings
    config = get_settings()
    with closing(psycopg2.connect(host=config.pg_host, port=config.pg_port, user=config.pg_user,
                                 password=config.pg_password, dbname=config.pg_database,
                                 options="-c default_transaction_read_only=on -c statement_timeout=30000")) as conn:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        report, rows = read_report(conn, codes, cutoff)
    path = save(args.out, report, rows)
    print(json.dumps({"file": str(path), **{key: report[key] for key in (
        "as_of", "complete", "complete_by_delay_seconds", "market_minutes_5000", "attempts",
        "sampled_minutes", "missing_minutes", "storage_quality", "outside_roster")}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
