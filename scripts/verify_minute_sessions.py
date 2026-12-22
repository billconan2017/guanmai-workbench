"""Recheck disputed sessions against raw THS daily bars. No production table/pack writes.

By default print the plan. --run contacts the configured Liangmai gateway and publishes
verified receipts only in derived/minute_recheck. These are post-hoc observations.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import csv
from datetime import date, datetime, timedelta
import fcntl
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.market_hours import time_grid

SH = ZoneInfo("Asia/Shanghai")
API = "kline_vip_history"
DAY = "2026-09-09"
AUDIT = Path.home() / ".local/share/guanmai/research/turnover/0909量价偏差逐股.csv"
CALENDAR = Path("/srv/guanmai/market/base/A股交易基础数据/交易日历.csv")
TIMES = tuple(time_grid(1))
OHLC = ("o", "h", "l", "c")
FIELDS = (*OHLC, "v", "a")
PER_MINUTE = 80


def _now():
    return datetime.now(SH)


def _root():
    default = Path.home() / ".local/share/guanmai/warehouse/chart_bars"
    return Path(os.getenv("GUANMAI_CHART_ROOT") or default).parent


def _save(path, payload):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as fd:
        json.dump(payload, fd, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        fd.flush()
        os.fsync(fd.fileno())
    os.replace(fd.name, path)


def _read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


@lru_cache(maxsize=3)
def _trading_day(day):
    if date.fromisoformat(day).weekday() >= 5:
        return False
    try:
        with CALENDAR.open(encoding="utf-8-sig") as src:
            for row in csv.DictReader(src):
                if row["日期"] == day and row["交易所"] == "SSE":
                    return row["是否交易"] != "休市"
    except (OSError, KeyError, UnicodeError):
        pass
    return True  # protect the session on an unknown weekday


def _protected(now):
    minute = now.hour * 60 + now.minute
    # Thirty seconds of headroom before the 08:45 guard for a queued request.
    return ((525 <= minute <= 995 or (minute == 524 and now.second >= 30))
            and _trading_day(now.date().isoformat()))


def _daily(day):
    from app.services.fuyao_daily import BASE, RECENT, _ms, _root as daily_root
    root = daily_root()
    manifest = _read(root / "manifest.json")
    if manifest.get("adjustment") != "n" or not manifest["first_day"] <= day <= manifest["last_day"]:
        raise ValueError("unadjusted daily base unavailable")
    refs = {}
    for kind in (BASE, RECENT):
        file = manifest["datasets"][kind]["index"]
        if not file:
            continue
        if not re.fullmatch(r"[a-f0-9]{64}[.]parquet", file):
            raise ValueError("unsafe reference")
        table = pq.read_table(root / file, filters=[("date_ms", "=", _ms(day))],
                              use_threads=False, partitioning=None)
        for r in table.to_pylist():
            if r["volume"] > 0 and r["turnover"] > 0:
                refs[r["thscode"]] = (r["open_price"], r["high_price"], r["low_price"],
                                      r["close_price"], r["volume"] / 100, r["turnover"])
    return refs


def _ticker(c):
    if not re.fullmatch(r"(?:00|30|60|68|43|83|87|88|92)[0-9]{4}", c):
        raise ValueError("invalid instrument")
    return c + (".SH" if c.startswith("6") else ".SZ" if c.startswith(("0", "3")) else ".BJ")


def plan(path, refs):
    """Use the audited minute aggregates but re-read the dated, unadjusted daily reference."""
    result, seen = [], set()
    with path.open(encoding="utf-8-sig") as file:
        for row in csv.DictReader(file):
            code = row["code"]
            ref = refs.get(_ticker(code))
            received = tuple(float(row["f" + key]) for key in FIELDS)
            if code in seen or not ref or not all(math.isclose(v, e, abs_tol=1e-6, rel_tol=0)
                                                   for v, e in zip(received, ref)):
                raise ValueError("duplicate or mismatched daily reference")
            seen.add(code)
            values = tuple(float(row[k]) for k in FIELDS)
            if not all(math.isfinite(n) for n in values):
                raise ValueError("invalid aggregate")
            price = values[:4] != ref[:4]
            dv = values[4] - ref[4]
            da = values[5] - ref[5]
            if price or abs(dv) > .5 or abs(da) > max(241, ref[5] * 1e-6):
                priority = 0 if abs(da) > 10000 else 1 if price else 2
                result.append(dict(code=code, priority=priority, price_conflict=price, original_delta=da))
    if not seen:
        raise ValueError("empty audit")
    return sorted(result, key=lambda x: (x["priority"], -abs(x["original_delta"]), x["code"]))


def validate(code, day, data, ref, observed):
    """Require 241 genuine Shanghai wall times, with no fills, price edits or volume allocation."""
    receipt = dict(code=code, day=day, api=API, observed_at=observed.astimezone(SH).isoformat(),
                   adjustment="n", status="invalid", items=[], checks={})
    checks = receipt["checks"]
    checks["rows"] = len(data) if isinstance(data, list) else 0
    if checks["rows"] != len(TIMES):
        receipt["reason"] = "wrong_count"
        return receipt
    items = []
    for slot, row in zip(TIMES, data):
        if not isinstance(row, dict) or row.get("t") != f"{day} {slot}:00":
            receipt["reason"] = "wrong_session_or_order"
            return receipt
        if (any(str(row[k]).upper() not in (code, _ticker(code)) for k in ("code", "full_code") if k in row)
                or row.get("cq", "n") != "n" or row.get("adjustment", "n") != "n"):
            receipt["reason"] = "identity_or_adjustment"
            return receipt
        if any(type(row.get(k)) not in (int, float) or not math.isfinite(row[k]) for k in FIELDS):
            receipt["reason"] = "invalid_fields"
            return receipt
        o, h, l, c, v, a = (row[k] for k in FIELDS)
        if not (0 < l <= min(o, c) <= max(o, c) <= h and v >= 0 and a >= 0):
            receipt["reason"] = "invalid_bar"
            return receipt
        items.append({k: row[k] for k in ("t", *FIELDS)})
    daily = (items[0]["o"], max(x["h"] for x in items), min(x["l"] for x in items), items[-1]["c"],
             math.fsum(x["v"] for x in items), math.fsum(x["a"] for x in items))
    dv, da = (round(daily[i] - ref[i], 6) for i in (4, 5))
    # Same daily thresholds as the unadjusted reference check in pack_native_minutes.
    checks.update(reference=dict(zip(FIELDS, ref)), daily=dict(zip(FIELDS, daily)),
                  ohlc_match=daily[:4] == ref[:4], volume_lots_delta=dv, amount_yuan_delta=da,
                  amount_tolerance=max(241, ref[5] * 1e-6),
                  inconsistent_zero_pairs=sum((r["v"] == 0) != (r["a"] == 0) for r in items))
    if not checks["ohlc_match"] or abs(dv) > 1 or abs(da) > checks["amount_tolerance"]:
        receipt["reason"] = "daily_conflict"
    elif checks["inconsistent_zero_pairs"]:
        receipt["reason"] = "unverified_zero_pair"
    else:
        receipt.update(status="ready", items=items)
    return receipt


def _already_ready(path, code, day, ref):
    try:
        data = _read(path)
        if (data.get("status") != "ready" or data.get("api") != API or data.get("adjustment") != "n"
                or data.get("code") != code or data.get("day") != day):
            return False
        at = datetime.fromisoformat(data["observed_at"])
        return at.tzinfo is not None and validate(code, day, data["items"], ref, at)["status"] == "ready"
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


async def acquire(day, requests, refs, root, limit, retry_failed=False):
    from app.liangmai.bucket import history_lane
    from app.liangmai.client import liangmai
    from app.services.quote_calibrate import minute_request
    if liangmai.gateway != "https://liangmai.pro/api/gateway" or not liangmai.settings.liangmai_token:
        raise ValueError("gateway configuration unavailable")
    slots = [datetime.fromisoformat(f"{day} {t}").replace(tzinfo=SH) for t in TIMES]
    meter = root / "budget.json"
    budget = _read(meter)
    attempts = budget.get("completed", [])
    total = Counter()
    stop = None
    lane = history_lane.set("historical")
    try:
        await liangmai.connect()
        for job in requests:
            if total["attempted"] >= limit:
                break
            code = job["code"]
            # VIP 1m returns 500 on BJ symbols. The BJ endpoint starts at
            # five minutes. Keep those days disputed, without sending an
            # unsupported request or tripping the mainland cooldown.
            if _ticker(code).endswith(".BJ"):
                total["unsupported_bj"] += 1
                continue
            ref = refs[_ticker(code)]
            dest = root / day / f"{code}.json"
            failure = dest.parent / "failed" / dest.name
            if _already_ready(dest, code, day, ref):
                total["skipped_ready"] += 1
                continue
            if failure.is_file() and not retry_failed:
                total["skipped_failed"] += 1
                continue
            if budget.get("pause_until", 0) > time.time():
                stop = "cooldown"
                break
            # Serial transport, starts <=80 per rolling minute. Keep completed
            # calls (a conservative bound on recent starts) across process restarts.
            attempts = [t for t in attempts if t > time.time() - 60]
            if len(attempts) >= PER_MINUTE:
                await asyncio.sleep(max(0, attempts[0] + 60.1 - time.time()))
                attempts = [t for t in attempts if t > time.time() - 60]
            if _protected(_now()):
                stop = "market_window"
                break
            params = minute_request(code, API, slots)
            total["attempted"] += 1
            _save(meter, dict(completed=attempts + [time.time()]))
            try:
                async with asyncio.timeout(24):
                    out = await liangmai.chart_request(API, params, timeout=18, on_attempt=None)
            except (TimeoutError, OSError):
                out = dict(ok=False, code="network_error")
            at = _now()
            attempts.append(time.time())
            total["upstream_calls"] += int(out.get("_meta", {}).get("remoteCalls", 0))
            if out.get("ok") and str(out.get("code")) == "0":
                receipt = validate(code, day, out.get("data"), ref, at)
            else:
                fault = str(out.get("code"))
                if not re.fullmatch(r"[0-9]{3,5}|network_error|invalid_response|deadline_exceeded", fault):
                    fault = "gateway_error"
                receipt = dict(code=code, day=day, api=API, observed_at=at.isoformat(),
                               adjustment="n", status="failed", reason=fault, items=[])
                stop = fault
                budget["pause_until"] = time.time() + max(60, float(out.get("_meta", {}).get("retryAfterSeconds") or 0))
            _save(meter, dict(completed=attempts, pause_until=budget.get("pause_until", 0)))
            _save(dest if receipt["status"] == "ready" else failure, receipt)
            total[receipt["status"]] += 1
            print(json.dumps({k: v for k, v in receipt.items() if k != "items"}), flush=True)
            if stop:
                break
    finally:
        history_lane.reset(lane)
        await liangmai.close()
    return dict(total, stopped=stop)


def write_disputes(root, day, queue):
    # Only rendered when the archive is the source. A failed retry must not
    # remove an existing warning from an unverified historical chart.
    path = root / day / "disputed.json"
    old = _read(path)
    codes = sorted(set(old.get("codes", [])) | {r["code"] for r in queue})
    _save(path, dict(day=day, adjustment="n", reference="fuyao", codes=codes))


def main():
    from dotenv import load_dotenv
    load_dotenv(Path.home() / ".config/guanmai/runtime.env", interpolate=False)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", default=DAY, choices=[DAY])
    parser.add_argument("--csv", type=Path, default=AUDIT)
    parser.add_argument("--limit", type=int, default=10, help="maximum new attempts this run")
    parser.add_argument("--run", action="store_true", help="perform bounded collection")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.limit < 1 or args.day >= _now().date().isoformat():
        parser.error("closed session and positive limit required")
    refs = _daily(args.day)
    queue = plan(args.csv, refs)
    print(json.dumps(dict(day=args.day, planned=len(queue), top=[x["code"] for x in queue[:10]],
                          priorities=Counter(x["priority"] for x in queue))), flush=True)
    if not args.run:
        return 0
    root = _root() / "derived/minute_recheck"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "writer.lock").open("a") as writer:
        try:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('{"stopped":"already_running"}')
            return 2
        write_disputes(root, args.day, queue)
        result = asyncio.run(acquire(args.day, queue, refs, root, args.limit, args.retry_failed))
    print(json.dumps(result), flush=True)
    return 2 if result["stopped"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
