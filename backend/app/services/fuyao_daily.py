"""Read-only chart reference, never a strategy input.

Keep the provider's immutable files and their actual receipt timestamps. A single
manifest publishes the verified, sorted base, amendments and corporate actions.
No query uses a signed link or mixes these unadjusted prices with adjusted bars.
"""
from __future__ import annotations

from datetime import date, datetime, time
from functools import lru_cache
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from time import monotonic

import duckdb
import pyarrow.compute as pc
import pyarrow.parquet as pq

from app.adapters.fuyao import ReferenceUnavailable, SH, full_code
from app.adapters.fuyao_dump import KINDS, download

BASE, RECENT, EVENTS = KINDS
_MIN_BASE = 1900, 2000    # reject a mislabeled ten-session dump or truncated base
_MIN_RECENT = 10
_BARS = ("open_price", "high_price", "low_price", "close_price", "volume", "turnover")
_ACTIONS = ("dividend_per_share", "per_share_bonus", "allotment_ratio", "allotment_price")
_KEY = "thscode, date_ms"
_VIEW = f"{_KEY}, " + ", ".join(_BARS)
_META = dict(src_chain=["fuyao"], adjustment="n", volume_unit="手", amount_unit="元")


def _root():
    bars = Path(os.getenv("GUANMAI_CHART_ROOT") or Path.home() / ".local/share/guanmai/warehouse/chart_bars")
    return Path(os.getenv("GUANMAI_FUYAO_DAILY_ROOT") or bars.parent / "fuyao_daily")


def _now():
    return datetime.now(SH).isoformat(timespec="seconds")


def _day(value):
    return date.fromisoformat(str(value)).isoformat()


def _ms(day):
    return int(datetime.combine(date.fromisoformat(_day(day)), time.min, SH).timestamp() * 1000)


def _date(ms):
    # Do not hardcode UTC+8 here. Early corporate actions include 1991 DST.
    return datetime.fromtimestamp(ms / 1000, SH).date().isoformat()


def _read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def _publish(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as fd:
        json.dump(data, fd, ensure_ascii=False, allow_nan=False)
        fd.flush()
        os.fsync(fd.fileno())
    os.replace(fd.name, path)


def _file_sha(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def _fetch(root, kind, force):
    raw = root / "raw"
    record = raw / f"{kind}.receipt.json"
    receipt = _read(record)
    if receipt and not force:
        path = raw / receipt["file"]
        if path.is_file() and _file_sha(path) == receipt["sha256"]:
            return receipt
    start = monotonic()
    new = download(kind, raw)
    new.update(received_at=_now(), elapsed_s=round(monotonic() - start, 3))
    if receipt.get("sha256") == new["sha256"]:
        new["first_received_at"] = receipt.get("first_received_at", receipt["received_at"])
    _publish(record, new)
    return new


def _write_view(db, root, select, key):
    # Reading the full vendor Parquet for a single ticker is slow (only two row
    # groups for 10 million rows). Keep compact ordered groups for predicate pushdown.
    temp = root / ".building.parquet"
    temp.unlink(missing_ok=True)
    db.execute(f"COPY ({select} ORDER BY {key}) TO ? "
               "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 8192)", [str(temp)])
    sha = _file_sha(temp)
    path = root / f"{sha}.parquet"
    os.replace(temp, path)
    return path.name


def _mount(db, name, path):
    db.read_parquet(str(path), hive_partitioning=False).create_view(name, replace=True)


def _measure(db, kind, view):
    field = "ex_date_ms" if kind == EVENTS else "date_ms"
    numeric = _ACTIONS if kind == EVENTS else _BARS
    invalid = " OR ".join(f"{col} IS NULL OR NOT isfinite({col})" for col in numeric)
    if kind == EVENTS:
        invalid += " OR ticker IS DISTINCT FROM left(thscode, 6)"
    else:
        invalid += """ OR "interval" IS DISTINCT FROM '1d' OR adjusted IS DISTINCT FROM 'none'
          OR low_price <= 0 OR volume < 0 OR turnover < 0
          OR high_price < greatest(open_price,close_price,low_price)
          OR low_price > least(open_price,close_price) OR (date_ms+28800000)%86400000!=0"""
    rows, codes, days, first, last, bad = db.execute(f"""
        SELECT count(*), count(distinct thscode), count(distinct {field}), min({field}), max({field}),
               countif(thscode IS NULL OR NOT regexp_full_match(thscode,'[0-9]{{6}}[.](SH|SZ|BJ)')
                OR {field} IS NULL OR currency IS DISTINCT FROM 'CNY' OR {invalid})
        FROM {view}
    """).fetchone()
    if not rows or bad:
        raise ReferenceUnavailable(f"{kind}: invalid rows={bad}, total={rows}")
    if kind == EVENTS:
        dates = db.execute("SELECT DISTINCT ex_date_ms FROM events").fetchall()
        if any(_ms(_date(t)) != t for t, in dates):
            raise ReferenceUnavailable("factor timestamp not at Shanghai midnight")
    else:
        if kind == BASE and (days < _MIN_BASE[0] or codes < _MIN_BASE[1]):
            raise ReferenceUnavailable("ten-year base too short")
        if kind == RECENT and days != _MIN_RECENT:
            raise ReferenceUnavailable("recent window incomplete")
        if _date(last) > _now()[:10]:
            raise ReferenceUnavailable("future daily bar")
        if db.execute(f"SELECT 1 FROM {view} GROUP BY {_KEY} HAVING count(*)>1 LIMIT 1").fetchone():
            raise ReferenceUnavailable(f"{kind}: duplicate symbol and day")
    return dict(rows=rows, codes=codes, days=days, first_day=_date(first), last_day=_date(last))


def _actions(db, root, through):
    # Real event dumps can repeat equal records as well as disagree on the same
    # ticker/date. Preserve both in raw. Never guess at a sum or a latest revision.
    db.execute("""CREATE TEMP VIEW unique_events AS
        SELECT *, count(*) OVER (PARTITION BY thscode, ex_date_ms) AS variants
        FROM (SELECT DISTINCT * FROM events)""")
    dup, conflict, future, accepted = db.execute("""
        SELECT (SELECT count(*) FROM events)-count(*), countif(variants>1),
               countif(variants=1 AND ex_date_ms>?), countif(variants=1 AND ex_date_ms<=?)
        FROM unique_events""", [through, through]).fetchone()
    conflicts = [dict(thscode=c, day=_date(ms)) for c, ms in db.execute("""
        SELECT DISTINCT thscode, ex_date_ms FROM unique_events WHERE variants>1
        ORDER BY ex_date_ms, thscode""").fetchall()]
    file = _write_view(db, root, f"""SELECT thscode, ticker, ex_date_ms,
            dividend_per_share, per_share_bonus, allotment_ratio, allotment_price, currency FROM unique_events
        WHERE variants=1 AND ex_date_ms<={int(through)}""", "thscode, ex_date_ms")
    return dict(index=file, status="partial" if conflicts else "ready",
                identical_duplicates=dup, conflict_rows=conflict,
                conflicts=conflicts, pending_events=future, effective_rows=accepted)


def _merge(db, root, old_index, full):
    # Changes survive the next rolling 10-day window. Preserve rows not present
    # in the new feed. A rebuilt ten-year base supersedes old covered corrections.
    if old_index:
        _mount(db, "old", root / old_index)
    else:
        db.execute(f"CREATE TEMP VIEW old AS SELECT {_VIEW} FROM base WHERE false")
    first, last = db.execute("SELECT min(date_ms),max(date_ms) FROM recent").fetchone()
    base_end = db.execute("SELECT max(date_ms) FROM base").fetchone()[0]
    old_end = db.execute("SELECT max(date_ms) FROM old").fetchone()[0]
    if first > max(old_end or 0, base_end):
        # With no overlap there could be more than ten missing sessions.
        raise ReferenceUnavailable("increment has no overlap, refresh full base")
    if last < max(old_end or 0, base_end):
        raise ReferenceUnavailable("increment older than existing day")
    db.execute(f"""CREATE TEMP VIEW changes AS
        SELECT {_VIEW} FROM recent EXCEPT SELECT {_VIEW} FROM base WHERE date_ms>={int(first)}""")
    added, corrected = db.execute(f"""SELECT count(*) FILTER(b.date_ms IS NULL), count(*) FILTER(b.date_ms IS NOT NULL)
          FROM changes c LEFT JOIN base b USING ({_KEY})""").fetchone()
    keep = f"WHERE o.date_ms>{int(base_end)}" if full else ""
    db.execute(f"""CREATE TEMP VIEW patch AS SELECT o.* FROM old o ANTI JOIN recent r USING ({_KEY})
          {keep} UNION ALL SELECT * FROM changes""")
    db.execute(f"""CREATE TEMP VIEW combined AS SELECT b.* FROM base b ANTI JOIN patch p USING ({_KEY})
          UNION ALL SELECT * FROM patch""")
    rows, codes, days, first_ms, last_ms = db.execute("""SELECT count(*),count(distinct thscode),
         count(distinct date_ms),min(date_ms),max(date_ms) FROM combined""").fetchone()
    index = None
    if db.execute("SELECT 1 FROM patch LIMIT 1").fetchone():
        index = _write_view(db, root, "SELECT * FROM patch", _KEY)
    return (dict(rows=rows, codes=codes, days=days, first_day=_date(first_ms), last_day=_date(last_ms)),
            dict(index=index, added=added, corrected=corrected))


def _build(root, receipts, old):
    with duckdb.connect(":memory:", config={"threads": 3, "memory_limit": "1500MB",
                                            "temp_directory": str(root / ".temp")}) as db:
        previous = old.get("datasets", {})
        base = previous.get(BASE, {})
        rebuild = base.get("sha256") != receipts[BASE]["sha256"] or not (root / base.get("index", "")).is_file()
        if rebuild:
            _mount(db, "raw_daily", root / "raw" / receipts[BASE]["file"])
            base = dict(**receipts[BASE], **_measure(db, BASE, "raw_daily"),
                        index=_write_view(db, root, f"SELECT {_VIEW} FROM raw_daily", _KEY))
        _mount(db, "base", root / base["index"])
        _mount(db, "recent", root / "raw" / receipts[RECENT]["file"])
        recent = dict(**receipts[RECENT], **_measure(db, RECENT, "recent"))
        old_patch = previous.get(RECENT, {}).get("index")
        if old_patch and not (root / old_patch).is_file():
            # Do not discard older corrections when the rolling window has moved.
            if receipts[BASE]["received_at"] <= old["as_of"] or base["last_day"] < old["last_day"]:
                raise ReferenceUnavailable("restore missing increment from fresh --full")
            old_patch = None
        summary, delta = _merge(db, root, old_patch, rebuild)
        recent.update(delta)
        _mount(db, "events", root / "raw" / receipts[EVENTS]["file"])
        events = dict(**receipts[EVENTS], **_measure(db, EVENTS, "events"),
                      **_actions(db, root, _ms(summary["last_day"])))
    return dict(**summary, **_META, schema_version=2, day=summary["last_day"], as_of=_now(),
                status="ready", gaps=[], datasets={BASE: base, RECENT: recent, EVENTS: events})


def status():
    root = _root()
    result = _read(root / "manifest.json")
    if not result:
        result = dict(**_META, status="missing", day=None, as_of=None, datasets={}, gaps=["no_snapshot"])
    for kind, dataset in result["datasets"].items():
        index = dataset.get("index")
        if index and not (root / index).is_file():
            result.update(status="partial")
            result["gaps"].append(f"{kind}: missing index")
    attempt = _read(root / "attempt.json")
    if attempt.get("error"):
        result.update(last_error=attempt, gaps=[*result["gaps"], attempt["error"]])
        if result["status"] == "ready":
            result["status"] = "partial"
    return result


def refresh(day=None, *, full=False):
    """Collector-only. The day is a coverage requirement, never a historical fetch date."""
    target = _day(day) if day else None
    root = _root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = _read(root / "manifest.json")
        started = _now()
        try:
            receipts = {}
            patch = old.get("datasets", {}).get(RECENT, {}).get("index")
            restore = bool(patch and not (root / patch).is_file())
            for kind in KINDS:
                recent = _read(root / "raw" / f"{kind}.receipt.json")
                today = recent.get("received_at", "")[:10] == started[:10]
                lagging = target and old and old["last_day"] < target
                force = (kind != BASE or full) and (not today or bool(lagging) or restore)
                receipts[kind] = _fetch(root, kind, force)
            previous = old.get("datasets", {})
            if (old.get("schema_version") == 2 and all(
                    previous.get(k, {}).get("sha256") == receipts[k]["sha256"] and
                    (not previous[k]["index"] or (root / previous[k]["index"]).is_file()) for k in KINDS)):
                result = old
            else:
                result = _build(root, receipts, old)
                _publish(root / "manifest.json", result)
            if target and result["last_day"] < target:
                raise ReferenceUnavailable(f"latest day {result['last_day']} before requested {target}")
        except Exception as exc:
            error = str(exc) if isinstance(exc, ReferenceUnavailable) else type(exc).__name__
            _publish(root / "attempt.json", dict(at=started, error=error))
            raise ReferenceUnavailable(error) from None
        _publish(root / "attempt.json", dict(at=started, changed=result is not old))
        return dict(result, changed=result is not old)


@lru_cache(maxsize=4)
def _index_metadata(path):
    # Index files are immutable and named by SHA-256. Reopening the same large
    # footer and scheduling a scanner for every row group is expensive under load.
    metadata = pq.read_metadata(path)
    ranges = []
    for i in range(metadata.num_row_groups):
        stat = metadata.row_group(i).column(0).statistics
        if not stat or not stat.has_min_max:
            raise ReferenceUnavailable("missing symbol index")
        ranges.append((stat.min, stat.max))
    return metadata, ranges


def _slice(path, symbol, field, left, right):
    metadata, ranges = _index_metadata(path)
    groups = [i for i, (lo, hi) in enumerate(ranges) if lo <= symbol <= hi]
    if not groups:
        return []
    with pq.ParquetFile(path, metadata=metadata) as reader:
        table = reader.read_row_groups(groups, use_threads=False)
    include = pc.and_(pc.greater_equal(table[field], left), pc.less_equal(table[field], right))
    table = table.filter(pc.and_(pc.equal(table["thscode"], symbol), include))
    return table.to_pylist()


def history(code, start=None, end=None, limit=3000):
    """Local reference history. Receipt dates do not establish historical point-in-time access."""
    symbol = str(code).upper()
    if not re.fullmatch(r"[0-9]{6}[.](?:SH|SZ|BJ)", symbol):
        symbol = full_code(symbol)
    left = _ms(start) if start else 0
    right = _ms(end) if end else 2**62
    if right < left or not 1 <= int(limit) <= 5000:
        raise ValueError("invalid history range")
    manifest = status()
    out = dict(**_META, day=manifest["day"], as_of=manifest["as_of"], code=symbol[:6],
               thscode=symbol, items=[], events=[], status=manifest["status"], gaps=manifest["gaps"])
    datasets = manifest["datasets"]
    if not datasets:
        return out
    rows = {}
    # Without one of the price indexes a corrected close might revert silently.
    if any(gap in (f"{BASE}: missing index", f"{RECENT}: missing index") for gap in out["gaps"]):
        out["status"] = "missing"
        return out
    for kind in KINDS:
        file = datasets[kind].get("index")
        if not file or f"{kind}: missing index" in out["gaps"]:
            continue
        field = "ex_date_ms" if kind == EVENTS else "date_ms"
        for row in _slice(_root() / file, symbol, field, left, right):
            t = _date(row[field])
            if kind == EVENTS:
                out["events"].append(dict(t=t, **{key: row[key] for key in _ACTIONS}))
            else:
                o, h, l, c, v, a = (row[k] for k in _BARS)
                rows[t] = dict(t=t, o=o, h=h, l=l, c=c, v=v / 100, a=a, volume_shares=v, src="fuyao")
    out["items"] = [rows[t] for t in sorted(rows)[-int(limit):]]
    if not rows:
        out.update(status="missing", gaps=["no_bars_in_range"])
    return out
