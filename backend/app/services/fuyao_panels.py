"""Read-only THS references, isolated from trading, breadth and native minute bars.

Only collect() calls the provider. A final auction snapshot has NO history
parameter. The historical short-term benchmark is a different, smaller pool.
Neither API's response timestamp is the exchange's auction timestamp.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date, datetime
import fcntl
import json
import math

import httpx
from sqlalchemy import text

from app.adapters import fuyao
from app.database import engine
from app.services import market_session


PATHS = {
    "auction": "/api/a-share/auction/snapshot",
    "benchmark": "/api/a-share/auction/short-term-benchmark",
    "limit_up": "/api/a-share/special-data/limit-up-pool",
}
FIELDS = {
    "auction": ("auction_price", "auction_pct", "auction_volume", "auction_amount",
                "auction_unmatched", "auction_turnover_pct", "auction_yesterday_ratio_pct",
                "auction_volume_ratio", "pre_close_price", "open_price", "last_price",
                "float_market_cap"),
    "benchmark": ("auction_pct", "tags"),
    "limit_up": ("is_st", "is_new", "last_price", "price_change_ratio_pct", "limit_up_time",
                 "limit_up_reason", "continue_day_text", "continue_day_cnt", "seal_money",
                 "max_seal_money", "open_times"),
}


def _now():
    return datetime.now(fuyao.SH)


def _path(kind, day):
    if kind not in PATHS or date.fromisoformat(day).isoformat() != day:
        raise ValueError("invalid reference panel or day")
    return fuyao._quota_dir() / "panels" / day / f"{kind}.json"


def _empty(kind, day, reason):
    return dict(source="fuyao", kind=kind, day=day, status="missing", reason=reason,
                count=0, items=[], missing_codes=[], requests=0, source_at=None,
                provider_at=None, received_at=None)


def read(kind, day):
    """Local-only. A missing day must never inherit the prior session's data."""
    path = _path(kind, day)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return _empty(kind, day, "not_collected")
    except (OSError, ValueError):
        return _empty(kind, day, "invalid_snapshot")
    if (not isinstance(data, dict) or data.get("kind") != kind or data.get("day") != day
            or data.get("source") != "fuyao" or data.get("status") not in ("ready", "partial")
            or not isinstance(data.get("items"), list) or not data["items"]
            or data.get("count") != len(data["items"])):
        return _empty(kind, day, "invalid_snapshot")
    return {**data, "requests": 0}


async def _candidates(day, previous):
    # Prefer the exact names captured at 09:15, even when the day's poll aborted.
    async with engine.connect() as conn:
        codes = (await conn.execute(text(
            "SELECT codes FROM wb_auction_poll_days WHERE trade_date=:d"), {"d": day})).scalar()
    if codes:
        return codes, "auction_poll"
    from app.services.auction_poll import frozen_universe
    codes, _, provenance = await frozen_universe(day)
    if not previous or provenance.get("previous_date") != previous:
        return [], None
    return codes, "prior_review"


def _normalize(kind, raw, expected):
    counts = Counter(row["thscode"] for row in raw
                     if isinstance(row, dict) and isinstance(row.get("thscode"), str))
    result = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        code = str(row.get("ticker") or "")
        try:
            symbol = fuyao.full_code(code)
        except ValueError:
            continue
        if (symbol != row.get("thscode") or counts[symbol] != 1
                or (expected and symbol not in expected) or not isinstance(row.get("name"), str)):
            continue
        key = {"auction": "auction_price", "benchmark": "auction_pct", "limit_up": "last_price"}[kind]
        val = row.get(key)
        if type(val) not in (int, float) or not math.isfinite(val) or (kind != "benchmark" and val <= 0):
            continue
        result[symbol] = dict(code=code, thscode=symbol, name=row["name"],
                              **{k: row.get(k) for k in FIELDS[kind]})
    missing = [s[:6] for s in expected if s not in result]
    return list(result.values()), missing


def _check_page(data, kind, day, midnight, received, page):
    if not isinstance(data, dict) or not isinstance(data.get("item"), list):
        raise fuyao.ReferenceUnavailable("invalid_response")
    timestamp = data.get("timestamp")
    if type(timestamp) is not int or not 10**12 <= timestamp < 10**13:
        raise fuyao.ReferenceUnavailable("invalid_timestamp")
    provider_at = datetime.fromtimestamp(timestamp / 1000, fuyao.SH)
    if data.get("date", day) != day or data.get("date_ms", midnight) != midnight:
        raise fuyao.ReferenceUnavailable("wrong_session")
    if kind == "auction":
        # The documented example uses final/ready. Field probes also returned
        # closed/final; either requires a non-live phase and a fresh receipt.
        phase, status = data.get("auction_phase"), data.get("data_status")
        final = (phase == "final" and status == "ready") or (
            status == "final" and isinstance(phase, str) and phase not in ("", "live", "pre", "pending"))
        if (provider_at.date().isoformat() != day or received.date().isoformat() != day
                or provider_at.strftime("%H:%M") < "09:25"
                or not -5 <= (received - provider_at).total_seconds() <= 120
                or not final):
            raise fuyao.ReferenceUnavailable("final_unconfirmed")
    if kind == "benchmark" and (data.get("date") != day or data.get("date_ms") != midnight):
        raise fuyao.ReferenceUnavailable("unconfirmed_session")
    if kind == "limit_up":
        meta = data.get("pagination")
        if (not isinstance(meta, dict) or meta.get("page") != page
                or type(meta.get("total")) is not int or type(meta.get("pages")) is not int
                or not 0 <= meta["pages"] <= 50 or meta["total"] < 0):
            raise fuyao.ReferenceUnavailable("invalid_pagination")
        return provider_at, meta["total"], meta["pages"]
    return provider_at, data.get("total", len(data["item"])), 1


def _fetch(kind, day, symbols, pool, result):
    midnight = int(datetime.fromisoformat(day).replace(tzinfo=fuyao.SH).timestamp() * 1000)
    params = {"auction": dict(thscodes=",".join(symbols), stage="final"),
              "benchmark": dict(date=day), "limit_up": dict(date_ms=midnight, size=200)}[kind]
    headers = {"X-api-key": fuyao._credential()}
    raw = []
    page = pages = 1
    with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
        while page <= pages:
            if kind == "limit_up":
                params["page"] = page
            with fuyao.quota(kind) as observe:
                result["requests"] += 1
                response = client.get("https://fuyao.aicubes.cn" + PATHS[kind],
                                      params=params, headers=headers)
                received = _now()
                observe(response)
            envelope = response.json() if response.status_code == 200 else {}
            code = envelope.get("code") if isinstance(envelope, dict) else None
            if type(code) is not int or code != 0:
                result.update(http_status=response.status_code, api_code=code if type(code) is int else None)
                raise fuyao.ReferenceUnavailable("request_rejected")
            data = envelope.get("data")
            provider_at, total, count = _check_page(data, kind, day, midnight, received, page)
            if page == 1:
                expected, pages = total, count
            if (total, count) != (expected, pages) or not data["item"]:
                raise fuyao.ReferenceUnavailable("empty_or_unstable_page")
            raw.extend(data["item"])
            page += 1
    items, missing = _normalize(kind, raw, symbols)
    if not items:
        raise fuyao.ReferenceUnavailable("no_valid_rows")
    partial = bool(missing or len(items) != expected or len(items) != len(raw))
    result.update(status="partial" if partial else "ready", reason="incomplete" if partial else None,
                  items=items, count=len(items), missing_codes=missing, expected=len(symbols) or expected,
                  invalid_rows=len(raw) - len(items), pool=pool, api=PATHS[kind],
                  day_basis={"auction": "session_final", "benchmark": "response_date",
                             "limit_up": "request_date_ms"}[kind],
                  provider_at=provider_at.isoformat(), received_at=received.isoformat(),
                  source_at=provider_at.isoformat() if kind == "limit_up" else None)
    if kind == "auction":
        result.update(auction_phase=data["auction_phase"], data_status=data["data_status"])


def _locked_fetch(kind, day, symbols, pool):
    path = _path(kind, day)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = read(kind, day)
        if result["status"] != "missing":
            return result
        try:
            _fetch(kind, day, symbols, pool, result)
            fuyao._record(path, result)
        except fuyao.ReferenceUnavailable as exc:
            result["reason"] = str(exc)
        except (ValueError, httpx.HTTPError):
            return {**_empty(kind, day, "transport_or_payload"), "requests": result["requests"]}
        return result


async def collect(kind, day, *, codes=None):
    """One final batch of <=100 local candidates, dated benchmark, or dated EOD pool."""
    cached = read(kind, day)
    if cached["status"] != "missing":
        return cached
    now = _now()
    today = now.date().isoformat()
    if day > today or (kind == "auction" and day != today):
        return _empty(kind, day, "unsupported_session")
    calendar = await market_session.stored_calendar()
    if not market_session.session_state(day, calendar)["is_trade_day"]:
        return _empty(kind, day, "closed_or_unknown")
    cutoff = "15:00" if kind == "limit_up" else "09:25"
    if day == today and now.strftime("%H:%M") < cutoff:
        return _empty(kind, day, "not_final_yet")
    symbols, pool = [], None
    if kind == "auction":
        if codes is None:
            previous = max((d for d in calendar if d < day), default=None)
            codes, pool = await _candidates(day, previous)
        else:
            pool = "explicit"
        try:
            symbols = list(dict.fromkeys(fuyao.full_code(c) for c in codes))
        except (ValueError, TypeError):
            return _empty(kind, day, "invalid_universe")
        if not 1 <= len(symbols) <= fuyao.MAX_BATCH:
            return _empty(kind, day, "invalid_universe")
    return await asyncio.to_thread(_locked_fetch, kind, day, symbols, pool)
