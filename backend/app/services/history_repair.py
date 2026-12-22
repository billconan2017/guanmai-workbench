"""Offline history repair. Keep raw packets and source units separate from live snapshots."""
from contextlib import contextmanager
from datetime import date, datetime, time
import json
import math
import os
from pathlib import Path
import re
import tempfile

import pyarrow as pa
import pyarrow.parquet as pq

from app.liangmai.parsing import records, source_date
from app.services import daily_warehouse as daily
from app.services.data_evidence import SH

DAILY = "kline_vip_history"
TICKS = "market_tick_history"


@contextmanager
def atomic_file(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    os.close(fd)
    temp = Path(name)
    try:
        yield temp
        with temp.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temp.unlink(missing_ok=True)


def daily_params(db, code, start, end):
    stored = db.execute("SELECT payload FROM series WHERE code=?", (code,)).fetchone()
    old = json.loads(stored[0]) if stored else []
    bridge = max((row["t"] for row in old if row["t"] <= start), default=start)
    suffix = "SH" if code.startswith(("60", "68")) else "SZ" if code.startswith(("00", "30")) else "BJ"
    return dict(full_code=f"{code}.{suffix}", interval="d", cq="f",
                st=bridge.replace("-", ""), et=end.replace("-", ""))


def merge_daily(db, code, sessions, start, end, payload, received_at, *, allow_separate_window=False, source_api=DAILY):
    """Re-read primary under SQLite's write lock. An overlap proves compatible qfq bases."""
    raw = records(payload)
    for row in raw:
        symbol = row.get("code") or row.get("dm") or row.get("full_code")
        if symbol and str(symbol).split(".")[0] != code:
            raise ValueError("response contains another symbol")
        adjustment = row.get("cq") or row.get("adjustment")
        if adjustment and adjustment not in ("f", "qfq", "前复权"):
            raise ValueError("response adjustment differs from requested qfq")
    incoming = daily.inspect(raw, sessions, start, end)
    if incoming["invalid_dates"] or incoming["conflict_dates"]:
        raise ValueError("invalid/conflicting daily bars")
    incoming_by_day = {row["t"]: row for row in incoming["items"]}
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT adjustment,payload,endpoint,fetched_at FROM series WHERE code=?", (code,)).fetchone()
        if previous and previous[0] != "f":
            raise ValueError("stored series adjustment differs from requested qfq")
        old = {row["t"]: row for row in json.loads(previous[1])} if previous else {}
        additions = {d: row for d, row in incoming_by_day.items() if d in sessions and start <= d <= end and d not in old}
        if old and additions:
            overlap = old.keys() & incoming_by_day.keys()
            if not overlap or any(not math.isclose(float(old[d][k]), incoming_by_day[d][k], abs_tol=0.000001)
                                  for d in overlap for k in ("o", "h", "l", "c")):
                # Never append a different adjustment vintage to the primary. A dated,
                # forward-adjusted gateway receipt can serve this range on its own.
                if allow_separate_window and incoming["status"]=="complete" and not incoming["suspended"]:
                    encoded=json.dumps(incoming["items"],ensure_ascii=False,allow_nan=False)
                    result=db.execute("""INSERT INTO series_windows(code,fetched_at,endpoint,payload)
                        SELECT ?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM series_windows
                        WHERE code=? AND endpoint=? AND payload=?)""",
                        (code,received_at,source_api,encoded,code,source_api,encoded))
                    detail={k:v for k,v in incoming.items() if k!="items"}
                    detail["storage"]="independent_qfq_window"
                    db.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?)",
                               (start,end,code,"complete",json.dumps(detail),received_at))
                    return "complete",len(additions) if result.rowcount else 0,""
                raise ValueError("qfq overlap absent or prices changed; original series preserved")
        combined = old | additions
        if additions:
            if previous:
                # Preserve the prior revision byte for byte alongside its original attribution.
                db.execute("""INSERT INTO series_windows(code,fetched_at,endpoint,payload)
                              SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM series_windows
                              WHERE code=? AND fetched_at IS ? AND endpoint IS ? AND payload=?)""",
                           (code,previous[3],previous[2],previous[1],code,previous[3],previous[2],previous[1]))
            value = json.dumps([combined[d] for d in sorted(combined)], ensure_ascii=False, allow_nan=False)
            db.execute("""INSERT INTO series VALUES(?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET
                          payload=excluded.payload,endpoint=excluded.endpoint,fetched_at=excluded.fetched_at""",
                       (code, "f", received_at, source_api, value))
        # Keep real suspensions as evidence but never manufacture bars for those dates.
        suspension_rows = [r for r in raw if source_date(r.get("t")) in incoming["suspended"]]
        checked = daily.inspect([*combined.values(), *suspension_rows], sessions, start, end)
        for prior, in db.execute("SELECT detail FROM checks WHERE code=? ORDER BY checked_at DESC", (code,)):
            listing = json.loads(prior).get("listing_date")
            if listing:
                checked = daily.apply_listing(checked, listing)
                break
        checked.pop("items")
        db.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?)",
                   (start, end, code, checked["status"], json.dumps(checked), received_at))
    return checked["status"], len(additions), ",".join(checked["missing"])


def tick_schema():
    stamp = pa.timestamp("us", tz="Asia/Shanghai")
    return pa.schema([("code", pa.string()), ("trade_date", pa.date32()), ("minute", stamp),
                      *((k, pa.float64()) for k in ("open", "high", "low", "close", "volume_native", "volume_shares", "amount_yuan")),
                      ("source_at", stamp), ("observed_at", stamp), ("quality", pa.string()), ("order_exact", pa.bool_())],
                     metadata={b"dataset": TICKS.encode(), b"schema_version": b"1", b"adjustment": b"n"})


def tick_rows(code, day, payload, received, daily_amount=None):
    """Chronological execution prices; infer lots/shares only from a corroborating daily yuan total."""
    rows = records(payload)
    if not rows:
        raise ValueError("empty/unrecognized tick data")
    dt = date.fromisoformat(day)
    if received.tzinfo is None:
        raise ValueError("tick receipt timestamp must include a timezone")
    ticks = []
    for row in rows:
        symbol = row.get("code") or row.get("dm") or row.get("ts_code")
        if symbol and str(symbol).split(".")[0] != code:
            raise ValueError("tick symbol mismatch")
        if source_date(row.get("d") or row.get("trade_date")) != day:
            raise ValueError("tick date missing or inconsistent")
        t = str(row.get("t", ""))
        if re.fullmatch(r"\d{6}", t):
            t = f"{t[:2]}:{t[2:4]}:{t[4:]}"
        at = datetime.combine(dt, time.fromisoformat(t), tzinfo=SH)
        if at > received:
            raise ValueError("tick timestamp is after packet receipt")
        clock = at.time()
        # The retained vendor tape also contains pre-open indications, boundary-late
        # prints and post-close records. Keep those in the raw receipt; they cannot
        # establish the price of a continuous-session minute.
        if clock < time(9, 25) and clock >= time(9, 15):
            continue
        if time(11, 30) < clock < time(11, 31) or time(15) < clock <= time(15, 30):
            continue
        if not (time(9, 25) <= clock <= time(11, 30) or time(13) <= clock <= time(15)):
            raise ValueError("tick outside exchange window")
        price, qty = float(row["p"]), float(row["v"])
        if not all(map(math.isfinite, (price, qty))) or price <= 0 or qty < 0:
            raise ValueError("invalid price or volume")
        if qty:
            ticks.append((at, price, qty))
    if not ticks:
        raise ValueError("no executions")
    stamps = [t[0] for t in ticks]
    ascending = all(a <= b for a, b in zip(stamps, stamps[1:]))
    descending = all(a >= b for a, b in zip(stamps, stamps[1:]))
    if descending and not ascending:
        ticks.reverse()
    elif not ascending:
        ticks.sort(key=lambda t: t[0])
    buckets = {}
    raw_value = 0
    for at, price, qty in ticks:
        minute = at.replace(second=0, microsecond=0)
        bar = buckets.setdefault(minute, dict(code=code, trade_date=dt, minute=minute, open=price, high=price, low=price,
                                              volume_native=0.0, nominal=0.0, observed_at=received,
                                              first_at=at, first_exact=True, last_exact=True))
        if at==bar["first_at"] and price!=bar["open"]:
            bar["first_exact"]=False
        if at!=bar.get("source_at"):
            bar["last_exact"]=True
        elif price!=bar["close"]:
            bar["last_exact"]=False
        bar["high"] = max(bar["high"], price)
        bar["low"] = min(bar["low"], price)
        bar.update(close=price, source_at=at)
        bar["volume_native"] += qty
        bar["nominal"] += qty * price
        raw_value += qty * price
    factors = [n for n in (1, 100) if daily_amount and daily_amount > 0 and
               abs(n * raw_value - daily_amount) <= max(1, 0.0001 * daily_amount)]
    unit = factors[0] if len(factors) == 1 else None
    for bar in buckets.values():
        nominal = bar.pop("nominal")
        bar.pop("first_at")
        first_exact, last_exact = bar.pop("first_exact"), bar.pop("last_exact")
        bar["order_exact"] = first_exact and last_exact
        bar.update(quality="verified" if unit else "unverified", amount_yuan=nominal * unit if unit else None,
                   volume_shares=bar["volume_native"] * unit if unit else None)
    return list(buckets.values())


def write_fragment(path, bars):
    with atomic_file(path) as temp:
        pq.write_table(pa.Table.from_pylist(bars, schema=tick_schema()), temp, compression="zstd")
        if pq.ParquetFile(temp).metadata.num_rows != len(bars):
            raise IOError("tick fragment read-back count mismatch")


def publish_day(path, fragments):
    """One row group per code, bounded memory. Preserve existing codes in subset runs."""
    fragments = {p.stem: p for p in fragments}
    if not fragments:
        return 0
    schema = tick_schema()
    count = 0
    with atomic_file(path) as temp, pq.ParquetWriter(temp, schema, compression="zstd") as writer:
        if path.exists():
            old = pq.ParquetFile(path)
            if not old.schema_arrow.equals(schema, check_metadata=True):
                raise ValueError("unrecognized tick warehouse schema")
            for i in range(old.num_row_groups):
                table = old.read_row_group(i)
                code = table["code"][0].as_py()
                if table["code"].unique().to_pylist() != [code]:
                    raise ValueError("mixed-symbol row group")
                if code in fragments:
                    replacement = pq.ParquetFile(fragments[code]).read(columns=["minute","quality"])
                    if (not set(table["minute"].to_pylist()) <= set(replacement["minute"].to_pylist()) or
                        table["quality"][0].as_py()=="verified" and replacement["quality"][0].as_py()!="verified"):
                        raise ValueError("partial retry would degrade a published stock-day")
                else:
                    writer.write_table(table)
                    count += len(table)
        for code, fragment in sorted(fragments.items()):
            table = pq.ParquetFile(fragment).read()
            if table["code"].unique().to_pylist() != [code] or len(table["minute"].unique()) != len(table):
                raise ValueError("fragment primary key mismatch")
            writer.write_table(table)
            count += len(table)
        writer.close()
        if pq.ParquetFile(temp).metadata.num_rows != count:
            raise IOError("tick partition read-back count mismatch")
    return count
