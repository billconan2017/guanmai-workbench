"""Morning cross-check of daily bands only. No orders, marks or account reads.

The scheduler checks the exchange calendar and supplies the prioritized list.
Static identity and open/previous-close comparisons may be reused on this day.
Only a live, timestamped quote and a new, bounded book request can seal a band.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import math
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

import httpx
from app.adapters import fuyao
from app.liangmai.client import LiangmaiClient
from app.liangmai.parsing import number, records, snapshot_records, source_date
from app.services import disclosure_guard as guard
from app.services import entry_limits, fuyao_panels, live_inputs
from app.services.data_evidence import SH, quote_time
from app.services.exit_limits import _price, _quote_ok, _same_code, _symbol
from app.youzi.client import YouziClient
from app.youzi.market import BID_ASK_PATH

from scripts import entry_watch
from scripts import rolling_fallback as snapshot
from scripts.youzi_ab import local_db, publish

# With a one-minute tick, <= 6 cold identities + 1 multi quote, one Youzi
# book and one THS snapshot. Never bypass shared gateway or THS quota checks.
BATCH = 6
INSTRUMENT = "ii ei name od pk pc is up dp trade_date"
QUOTE = "dm code p l h o pc yc v t sf src jys quote_source"
BOOK = "代码 最新 昨收 今开 最高 最低 涨停 跌停 t date 日期 trade_date 交易日期 uptime 更新时间"


def _now():
    return datetime.now(SH)


def _morning(at, day, start="09:30"):
    return at.date().isoformat() == day and start <= at.strftime("%H:%M") < "11:30"


def _read(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}


def _evidence(day, now):
    keys = [
        "basic_stock_list",
        "stockpool_strong",
        "stockpool_broken_board",
        "stockpool_limit_up",
    ]
    with closing(local_db()) as db, db.cursor() as cur:
        cur.execute(
            """SELECT api,fetched_at,payload,status FROM wb_evidence
                       WHERE trade_date=%s AND api=ANY(%s) AND fetched_at<=%s""",
            (day, keys, now),
        )
        evidence = {k: {"fetched_at": t, "payload": p, "status": s} for k, t, p, s in cur.fetchall()}
        # Before opening, the cached annual calendar often predates today's partition.
        # The exchange calendar may be reused across dates, never the roster or pools.
        evidence["basic_trade_calendar"] = {"payload": entry_watch.calendar(cur, now), "status": "ready"}
        return evidence


def _project(row, fields):
    # Persist only the fields needed for re-verification, never provider envelopes.
    result = {k: row[k] for k in fields.split() if k in row}
    for value in result.values():
        if not (
            type(value) in (float, int)
            and math.isfinite(value)
            or isinstance(value, str)
            and len(value) <= 64
            or value is None
        ):
            return {}
    return result


def _quotes(raw):
    # snapshot_records normalizes code from dm. Reject contradictory source
    # identities before doing that, even if one happens to be in the batch.
    for row in records(raw):
        symbol = str(row.get("dm") or row.get("code") or "").split(".")[0]
        if not symbol or not _same_code(row, symbol):
            return {}
    return _unique(snapshot_records(raw), "code", QUOTE)


def _batch_quotes(out):
    meta = out.get("_meta") or {}
    if out.get("ok"):
        return _quotes(out.get("data"))
    if (
        out.get("code") != "partial_data"
        or meta.get("api") != "market_quote_multi"
        or meta.get("source") != "liangmai"
        or meta.get("batchErrors")
        or not isinstance(meta.get("missingCodes"), list)
        or not meta.get("missingCodes")
    ):
        return {}
    omitted = {str(c).split(".")[0] for c in meta["missingCodes"]}
    return {c: q for c, q in _quotes(out.get("data")).items() if c not in omitted}


def _unique(rows, field, fields):
    grouped = defaultdict(list)
    for row in rows:
        if isinstance(row, dict):
            grouped[str(row.get(field, "")).split(".")[0]].append(row)
    return {c: _project(rr[0], fields) for c, rr in grouped.items() if len(rr) == 1}


def _snapshot(codes, day):
    """Use Fuyao batch time only to vet a same-day comparison, never as tick time."""
    symbols = [fuyao.full_code(c) for c in codes]
    headers = {"X-api-key": fuyao._credential()}
    with (
        httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client,
        fuyao.quota("rolling_snapshot") as observe,
    ):
        requested = _now()
        if not _morning(requested, day):
            return {}
        response = client.get(snapshot.URL, params={"thscodes": ",".join(symbols)}, headers=headers)
        received = _now()
        observe(response)
    if response.status_code != 200 or not _morning(received, day):
        return {}
    body = response.json()
    if not isinstance(body, dict) or type(body.get("code")) is not int or body["code"] != 0:
        return {}
    data = body.get("data")
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("item"), list)
        or not snapshot._same_date(data, received.date())
    ):
        return {}
    ms = data.get("timestamp")
    if type(ms) is not int or not 10**12 <= ms < 10**13:
        return {}
    batch = datetime.fromtimestamp(ms / 1000, SH)
    if not _morning(batch, day) or not 0 <= (received - batch).total_seconds() <= snapshot.MAX_DELAY:
        return {}
    valid = {r["code"] for r in snapshot._rows(data, symbols, received.date())}
    result = {}
    for r in data["item"]:
        if not isinstance(r, dict) or not isinstance(r.get("ticker"), str) or r.get("ticker") not in valid:
            continue
        code = r["ticker"]
        if r.get("thscode") != _symbol(code):
            continue
        base, opening, last, low, high = (
            _price(r.get(k)) for k in ("prev_price", "open_price", "last_price", "low_price", "high_price")
        )
        if all((base, opening, last, low, high)) and low <= min(opening, last) <= max(opening, last) <= high:
            result[code] = {
                "code": code,
                "day": day,
                "source": "fuyao",
                "status": "ready",
                "source_at": None,
                "requested_at": requested.isoformat(),
                "received_at": received.isoformat(),
                "batch_at": batch.isoformat(),
                "base": base,
                "opening": opening,
            }
    return result


def _valid_ths(x, code, now):
    day = now.date().isoformat()
    batch, received = (quote_time(x.get(k)) for k in ("batch_at", "received_at"))
    return bool(
        x.get("code") == code
        and x.get("source") == "fuyao"
        and x.get("day") == day
        and x.get("status") == "ready"
        and batch
        and received
        and received <= now
        and _morning(batch, day)
        and _morning(received, day)
        and 0 <= (received - batch).total_seconds() <= snapshot.MAX_DELAY
        and _price(x.get("base"))
        and _price(x.get("opening"))
    )


async def _call(client, api, params, day, timeout, *, preview=False, **kwargs):
    start = _now()
    floor = "08:00" if api == "basic_stock_instrument" else ("09:26" if preview else "09:30")
    if not _morning(start, day, floor) or (preview and start.strftime("%H:%M") >= "09:30"):
        return {}, start, start
    if api != BID_ASK_PATH:
        kwargs["deadline"] = lambda: start.replace(hour=11, minute=30, second=0, microsecond=0)
    try:
        result = await asyncio.wait_for(
            client.call(api, params, ttl=0, timeout=timeout, **kwargs), timeout + 1
        )
    except (TimeoutError, httpx.HTTPError, ValueError, OSError):
        result = {}
    return result, start, _now()


async def _prepare(lm, code, day):
    out, requested, received = await _call(lm, "basic_stock_instrument", {"full_code": code}, day, 5)
    raw = out.get("data") if out.get("ok") else None
    rows = [raw] if isinstance(raw, dict) and "ii" in raw else records(raw)
    if (
        len(rows) != 1
        or not _morning(received, day, "08:00")
        or received < requested
        or not rows[0].get("name")
        or not source_date(rows[0].get("od"))
        or number(rows[0].get("is")) is None
        or number(rows[0].get("pk")) != 0.01
        or not _same_code(rows[0], code)
        or rows[0].get("ei", _symbol(code)[-2:]) != _symbol(code)[-2:]
    ):
        return {}
    return {
        "row": _project(rows[0], INSTRUMENT),
        "requested": requested.isoformat(),
        "received": received.isoformat(),
    }


async def _fetch_pair(lm, codes, day, *, preview=False):
    yz = YouziClient()
    try:
        (quotes, start, end), (books, requested, received) = await asyncio.gather(
            _call(lm, "market_quote_multi", {"stock_codes": ",".join(codes)}, day, 9, preview=preview),
            _call(yz, BID_ASK_PATH, {"codes": "|".join(codes)}, day, 12, method="POST", preview=preview),
        )
    finally:
        await yz.close()
    # The shared gateway reports a partial batch as ok=False even when
    # all other symbols in it are complete. Keep only independently identified
    # rows, without borrowing a missing neighbour's quote or time.
    q = _batch_quotes(quotes)
    authorized = (
        books.get("ok") and books.get("code") == 0 and books.get("_meta", {}).get("httpStatus") == 200
    )
    b = _unique(books.get("data") or [], "代码", BOOK) if authorized else {}
    return {
        c: {
            "quote": q.get(c, {}),
            "book": b.get(c, {}),
            "requested_at": start.isoformat(),
            "quote_received_at": end.isoformat(),
            "book_requested": requested.isoformat(),
            "book_received": received.isoformat(),
        }
        for c in codes
    }


def _indicative(code, name, day, pair, now, panel):
    """09:26–09:29 comparison only. Cannot be promoted to an execution proof."""
    q, book = pair["quote"], pair["book"]
    stamp = quote_time(q.get("t"))
    base, opening = _price(q.get("yc")), _price(q.get("o"))
    result = dict(code=code, day=day, checked_at=now.isoformat(), status="incomplete",
                  execution_eligible=False, **pair)
    qr = quote_time(pair.get("quote_received_at"))
    if not (now.date().isoformat()==day and "09:26"<=now.strftime("%H:%M")<"09:30"
            and stamp and stamp.date()==now.date() and stamp.strftime("%H:%M")>="09:25"
            and qr and stamp<=qr<=now and _same_code(q,code)
            and q.get("src")!="youzi" and base and opening
            and str(book.get("代码","")).split(".")[0]==code
            and all(source_date(book[k])==day for k in
                    ("date","日期","trade_date","交易日期","uptime","更新时间","t") if k in book)
            and all(_price(book.get(k)) for k in ("昨收","今开","涨停","跌停"))):
        return result
    ths = entry_limits._ths_check(panel,code,day,now,base,opening)
    rule = entry_limits.reference_limits(code,name,q,day,_price(book["涨停"]))
    if ths=={} or rule["status"]=="unavailable":
        return result
    result["ths_auction"] = ths
    result["status"] = "aligned" if (ths and rule["status"]=="calculated"
        and base==_price(book["昨收"]) and opening==_price(book["今开"])
        and rule["lower"]==_price(book["跌停"])) else "disagreement"
    return result


def _verify(row, stamp, ev, warnings, panel):
    code, day, name = (row[k] for k in ("code", "day", "name"))
    q, b, x, ins = (row[k] for k in ("quote", "book", "ths", "instrument"))
    result = dict(row, verified_at=stamp.isoformat(), disclosure_at=warnings.get("asof"), proof=None)

    def fail(reason, status="pending"):
        return dict(result, status=status, reason=reason)

    if guard.block_for(warnings, code, name):
        return fail("disclosure_block", "blocked")
    if warnings.get("status") != "ready":
        return fail("disclosure_missing")
    requested, received, qs, qr, ir = (
        quote_time(row.get(k))
        for k in (
            "book_requested",
            "book_received",
            "requested_at",
            "quote_received_at",
            "instrument_received",
        )
    )
    if (
        not _morning(stamp, day)
        or not all(t and _morning(t, day) for t in (requested, received, qs, qr))
        or not qs <= qr <= stamp
        or not requested <= received <= stamp
        or (stamp - requested).total_seconds() > 15
        or not ir
        or not _morning(ir, day, "08:00")
        or ir > min(qs, requested)
    ):
        return fail("invalid_receipt_clock")
    identity = live_inputs.ordinary_identity(ins, q, code, day, stamp, ev)
    result["identity"] = identity
    if (
        not _quote_ok(q, code, stamp)
        or quote_time(q["t"]) > qr
        or not _morning(quote_time(q["t"]), day)
        or q.get("src") == "youzi"
    ):
        return fail("invalid_quote")
    if not identity:
        return fail("identity_unverified")
    if identity["name"] != name or not _same_code(ins, code):
        return fail("identity_mismatch", "conflict")
    if not _valid_ths(x, code, stamp):
        return fail("snapshot_missing")
    if not all(_price(b.get(k)) for k in ("昨收", "今开", "涨停", "跌停", "最低", "最新", "最高")):
        return fail("book_missing")
    if not (
        _price(q["yc"]) == x["base"] == _price(b["昨收"])
        and _price(q["o"]) == x["opening"] == _price(b["今开"])
    ):
        return fail("open_or_base_mismatch", "conflict")
    checks = live_inputs.pool_limit_checks(code, ev, stamp)
    # An instrument file may describe an earlier session. Only a matching
    # reference base makes its up/down fields usable for a disagreement check.
    matching = live_inputs.instrument_limits(ins, q, code, day, stamp)
    result["pool_checks"] = checks
    if any(t["upper"] != _price(b["涨停"]) for t in checks) or any(
        t["h"] != _price(b["涨停"]) or t["l"] != _price(b["跌停"]) for t in matching
    ):
        return fail("limit_conflict", "conflict")
    rows = entry_limits.crosscheck(
        code, day, identity, q, [b], requested=requested, received=received, now=stamp, panel=panel
    )
    if not rows or not entry_limits.usable(rows[0], code, day, stamp, q):
        return fail("crosscheck_rejected", "conflict")
    return dict(result, status="ready", reason=None, proof=rows[0])


def _save(path, row):
    old = _read(path)
    if old == row:
        return
    if old and (old.get("verified_at") or old.get("last_attempt_at")):
        # Preserve prior attempts for audit. The buyer only sees the atomic head.
        with (path.parent / ".history.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(old, ensure_ascii=False, allow_nan=False) + "\n")
    publish(path, row)


def _pending(folder, code, reason):
    path = folder / (code + ".json")
    row = _read(path)
    _save(path, dict(row, status="pending", reason=reason, last_attempt_at=_now().isoformat(), proof=None))


def _eligible(folder, codes, now, ev, warnings, panel):
    day = now.date().isoformat()
    todo = []
    for c, name in codes.items():
        path = folder / (c + ".json")
        previous = _read(path)
        status, reason = None, None
        if previous.get("status") == "conflict":
            # A later release of an unrelated alert must never clear a price conflict.
            continue
        if not entry_limits.MAIN.fullmatch(c):
            status, reason = "blocked", "outside_ordinary_main_board"
        elif not name or guard.block_for(warnings, c, name):
            status, reason = "blocked", "disclosure_or_name"
        elif previous.get("status") == "ready":
            proof = previous.get("proof") or {}
            disagree = (
                proof.get("code") != c
                or proof.get("t") != day
                or proof.get("name") != name
                or not _valid_ths(previous.get("ths", {}), c, now)
                or previous["ths"]["base"] != proof.get("base")
                or previous["ths"]["opening"] != proof.get("opening")
                or any(p["upper"] != proof.get("h") for p in live_inputs.pool_limit_checks(c, ev, now))
                or entry_limits._ths_check(panel, c, day, now, proof.get("base"), proof.get("opening"))
                is None
            )
            if disagree:
                status, reason = "conflict", "daily_recheck_conflict"
            else:
                continue
        else:
            todo.append(c)
            if previous.get("status") == "pending":
                continue
            status, reason = "pending", "awaiting_check" if _morning(now, day) else "preopen"
        _save(
            path,
            {
                "code": c,
                "name": name,
                "day": day,
                "status": status,
                "reason": reason,
                "proof": None,
                "verified_at": None,
            },
        )
    return todo


def _rotation(codes, state, lane, now, count):
    # Never retried first on repeated failures. Stable sort retains caller priority.
    times = state.setdefault(lane, {})
    ready = [c for c in codes if now.timestamp() - times.get(c, 0) >= 120]
    batch = sorted(ready, key=lambda c: times.get(c, 0))[:count]
    times.update({c: now.timestamp() for c in batch})
    return batch


async def _run(folder, codes, todo, state, now, ev):
    day = now.date().isoformat()
    instruments = state.setdefault("instruments", {})
    refs = state.setdefault("refs", {})
    missing = [c for c in todo if not instruments.get(c, {}).get("row")]
    cold = _rotation(missing, state, "identity_attempt", now, BATCH)
    stats = {"instruments": len(cold), "snapshots": 0, "checked": 0}
    # Existing THS auction receipt + at most one quote/book batch a minute.
    # After 09:30 fetch all three again independently, even on a matched preview.
    preview = "09:26" <= now.strftime("%H:%M") < "09:30"
    if not cold and not _morning(now, day) and not preview:
        return stats
    lm = LiangmaiClient()
    # Use the real shared budget, not the detached/injected test client.
    lm.settings = lm.settings.model_copy(update={"liangmai_max_attempts": 1})
    try:
        await lm.connect()
        for i in range(0, len(cold), 2):
            pair = cold[i : i + 2]
            items = await asyncio.gather(*(_prepare(lm, c, day) for c in pair))
            instruments.update(zip(pair, items, strict=True))
            for c, item in zip(pair, items, strict=True):
                if not item.get("row"):
                    _pending(folder, c, "identity_unavailable")
        if preview:
            batch = _rotation(todo,state,"preview_attempt",now,20)
            if batch:
                pairs = await _fetch_pair(lm,batch,day,preview=True)
                preview_file = folder/".preopen.json"
                rows = _read(preview_file)
                panel = fuyao_panels.read("auction",day)
                for c in batch:
                    rows[c]=_indicative(c,codes[c],day,pairs[c],_now(),panel)
                publish(preview_file,rows)
                stats["preopen_checked"] = len(rows)
                stats["preopen_aligned"] = sum(r["status"]=="aligned" for r in rows.values())
            return stats
        if not _morning(now, day) or not _morning(_now(), day):
            return stats
        active = []
        for c in todo:
            ins = instruments.get(c, {}).get("row")
            if not ins:
                continue
            if number(ins.get("is")) != 0 or ins.get("name") != codes[c]:
                _pending(folder, c, "instrument_inactive_or_renamed")
                # Never reuse a pre-open suspension for the entire session.
                instruments.pop(c)
            else:
                active.append(c)
        if ev.get("basic_stock_list", {}).get("status") != "ready":
            stats["error"] = "roster_missing"
            return stats
        if guard.screening(day, _now()).get("status") != "ready":
            stats["error"] = "disclosure_missing"
            return stats
        want = _rotation(
            [c for c in active if not _valid_ths(refs.get(c, {}), c, now)],
            state,
            "snapshot_attempt",
            now,
            snapshot.MAX_CODES,
        )
        if want:
            stats["snapshots"] = len(want)
            try:
                refs.update(_snapshot(want, day))
            except (
                fuyao.ReferenceUnavailable,
                httpx.HTTPError,
                OSError,
                ValueError,
                TypeError,
                ArithmeticError,
                KeyError,
            ):
                stats["error"] = "snapshot_unavailable"
        at = _now()
        for c in want:
            if not _valid_ths(refs.get(c, {}), c, at):
                _pending(folder, c, "snapshot_unavailable")
        todo_batch = _rotation(
            [c for c in active if _valid_ths(refs.get(c, {}), c, at)], state, "book_attempt", at, BATCH
        )
        if not todo_batch or not _morning(at, day):
            return stats
        # Both live sources start together; no fallback to an earlier book.
        updates = await _fetch_pair(lm, todo_batch, day)
        # Re-read local vetoes after the wire wait. Only sign after seeing the
        # final receipts, never at the timer's start time.
        panel = fuyao_panels.read("auction", day)
        warnings = guard.screening(day, _now())
        for c in todo_batch:
            ins = instruments[c]
            row = dict(
                day=day,
                code=c,
                name=codes[c],
                instrument=ins["row"],
                instrument_received=ins["received"],
                instrument_requested=ins["requested"],
                ths=refs[c],
                **updates[c],
            )
            _save(folder / (c + ".json"), _verify(row, _now(), ev, warnings, panel))
        stats["checked"] = len(todo_batch)
    finally:
        await lm.close()
    return stats


def refresh(codes: dict[str, str], now: datetime, root: Path):
    """One synchronous scheduler tick, always checked against the real Shanghai clock."""
    if now.utcoffset() is None:
        return {"status": "skipped", "reason": "naive_clock"}
    now = now.astimezone(SH)
    day = now.date().isoformat()
    actual = _now()
    if (
        not _morning(now, day, "08:00")
        or not _morning(actual, day, "08:00")
        or now > actual
        or now.weekday() >= 5
    ):
        return {"status": "skipped", "reason": "outside_window"}
    codes = {
        c: n for c, n in codes.items() if isinstance(c, str) and c.isascii() and c.isdigit() and len(c) == 6
    }
    folder = root / "bands" / day
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_path = folder / ".rotation.json"
    with (folder / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "skipped", "reason": "busy"}
        state = _read(state_path)
        ev = _evidence(day, actual)
        calendar = ev.get("basic_trade_calendar", {})
        if day not in {source_date(d) for d in calendar.get("payload") or []}:
            return {"status": "skipped", "reason": "unverified_session"}
        panel = fuyao_panels.read("auction", day)
        warnings = guard.screening(day, actual)
        todo = _eligible(folder, codes, actual, ev, warnings, panel)
        stats = {}
        key = actual.strftime("%H:%M")
        if todo and key != state.get("last_run"):
            state["last_run"] = key
            try:
                stats = asyncio.run(_run(folder, codes, todo, state, now, ev))
            finally:
                publish(state_path, state)
        counts = Counter(_read(folder / (c + ".json")).get("status", "pending") for c in codes)
        summary = dict(
            day=day,
            at=_now().isoformat(),
            status="ready" if not counts["pending"] and not counts["conflict"] else "partial",
            total=len(codes),
            ready=counts["ready"],
            pending=counts["pending"],
            blocked=counts["blocked"],
            conflict=counts["conflict"],
            **stats,
        )
        if actual.strftime("%H:%M")>="09:30" and (folder/".preopen.json").exists():
            preopen = _read(folder/".preopen.json")
            summary["preopen_checked"] = len(preopen)
            summary["preopen_aligned"] = sum(r["status"]=="aligned" for r in preopen.values())
        publish(folder / ".status.json", summary)
        return summary
