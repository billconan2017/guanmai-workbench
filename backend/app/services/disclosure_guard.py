"""Read the private disclosure watch once per batch, again before any new buy.

The producer resolves issuer identity, denials and releases from local receipts.
This reader checks the time and provenance of *each* remaining event. No remote
requests, news scans, account writes or dependence on a browser build.
"""

import json
import os
import re
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock

from app.services.data_evidence import SH, quote_time

_WATCH = "youzi_news"
_MATCHES = ("explicit_code", "code_with_roster", "prior_code_and_roster")
_WARNINGS = (
    "其他风险警示",
    "退市风险警示",
    "停牌",
    "终止上市",
    "行政处罚事先告知",
    "行政处罚决定",
    "监管立案",
)
_MAX_AGE = timedelta(minutes=5)
_NEWS_AGE = timedelta(minutes=20)
_ST = re.compile(r"^(?:XD|XR|DR)?S?\*?ST|^退市|退$")
_lock = Lock()
_last = None


def _code(value):
    symbol = str(value or "").strip().upper()
    code, dot, market = symbol.partition(".")
    if not re.fullmatch(r"[036489][0-9]{5}", code):
        return None
    exchange = "SH" if code.startswith("6") else "SZ" if code.startswith(("0", "3")) else "BJ"
    return code if not dot or market == exchange else None


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(SH) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _event(row, asof, *, release=False):
    if not isinstance(row, dict) or row.get("source") not in (_WATCH, "cninfo_reviewed"):
        return None
    code = _code(row.get("code"))
    name = row.get("name")
    allowed = ("clear_halt", "clear_risk") if release else _WARNINGS
    official = row["source"] == "cninfo_reviewed"
    if official:
        allowed = ("监管立案", "面值退市风险提示", "其他风险警示", "退市风险警示", "停牌")
        if (release or row.get("subject") != "issuer" or row.get("match") != "explicit_code"
                or not re.fullmatch(r"[0-9]{10}", str(row.get("id")))
                or not re.fullmatch(r"[a-f0-9]{64}", str(row.get("sha256")))):
            return None
    if not code or not isinstance(name, str) or not name.strip() or row.get("reason") not in allowed:
        return None
    if row.get("match") not in _MATCHES:
        return None
    pub, received, available = (
        _stamp(row.get(k)) for k in ("published_at", "received_at", "available_at")
    )
    if not pub or not received or not available or not pub <= received <= available <= asof:
        return None
    if (asof.date() - pub.date()).days >= 7:
        return None
    if official:
        expected = f"https://static.cninfo.com.cn/finalpage/{pub.date()}/{row['id']}.PDF"
        if row.get("url") != expected or (row["reason"] == "面值退市风险提示" and pub.date() != asof.date()):
            return None
        if row["reason"] == "停牌" and row.get("halt_day") != asof.date().isoformat():
            return None
    detail = row.get("detail") or row["reason"]
    if not isinstance(detail, str):
        return None
    # A one-day halt is not a permanent ST designation. Do not carry it
    # into a later session even if an old item was accidentally re-published.
    if not official and row["reason"] == "停牌" and "停牌一天" in detail:
        target = re.search(r"(\d{1,2})月(\d{1,2})日停牌一天", detail)
        if not target:
            return None
        month, day = int(target[1]), int(target[2])
        year = pub.year + int(month < pub.month)
        try:
            halt_day = pub.date().replace(year=year, month=month, day=day)
        except ValueError:
            return None
        if not asof.date() <= halt_day <= pub.date() + timedelta(days=7):
            return None
    return {
        "code": code,
        "name": name.strip(),
        "reason": row["reason"],
        "detail": detail,
        "published_at": pub.isoformat(),
        "received_at": received.isoformat(),
        "available_at": available.isoformat(),
        "source": row["source"],
        **({"halt_day": row["halt_day"]} if official and row["reason"] == "停牌" else {}),
        **({"url": row["url"], "publication_precision": "day"} if official else {}),
        "match": row["match"],
        "id": str(row.get("id") or ""),
        "sha256": str(row.get("sha256") or ""),
    }


def _read(path, day, now):
    checked = quote_time(now)
    result = {
        "day": day,
        "checked_at": checked.isoformat() if checked else None,
        "asof": None,
        "status": "missing",
        "items": [],
        "count": 0,
        "stale": False,
    }
    if checked is None or checked.date().isoformat() != day:
        return {**result, "reason": "核验时间与交易日不符"}
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {**result, "reason": "公告风险清单暂不可读"}
    if (
        not isinstance(data, dict)
        or data.get("day") != day
        or data.get("source") not in (_WATCH, "local_disclosures")
        or data.get("status") not in ("ready", "partial")
        or not isinstance(data.get("items"), list)
        or not isinstance(data.get("releases", []), list)
    ):
        return {**result, "reason": "缺少同日私有公告核验记录"}
    snapshot = _stamp(data.get("asof"))
    if not snapshot or snapshot.date() != checked.date() or snapshot > checked:
        return {**result, "reason": "公告清单时钟未核实"}
    latest = _stamp(data.get("latest_received_at"))
    fresh = (
        latest
        and latest.date() == checked.date()
        and latest <= snapshot
        and checked - latest <= _NEWS_AGE
    )
    stale = checked - snapshot > _MAX_AGE or not fresh
    invalid = data.get("count", len(data["items"])) != len(data["items"])
    active = {}
    for issuer in data["items"]:
        code = _code(issuer.get("code")) if isinstance(issuer, dict) else None
        if not code or not isinstance(issuer.get("events"), list) or not issuer["events"]:
            invalid = True
            continue
        for row in issuer["events"]:
            event = _event(row, snapshot)
            if not event or event["code"] != code:
                invalid = True
                continue
            active.setdefault(code, []).append(event)
    # collect() resolves releases in publication order. Check them again if
    # the producer ever includes the superseded item alongside the release.
    for row in data.get("releases", []):
        clear = _event(row, snapshot, release=True)
        if not clear:
            invalid = True
            continue
        targets = ("停牌",) if clear["reason"] == "clear_halt" else ("其他风险警示", "退市风险警示")
        code = clear["code"]
        active[code] = [
            e
            for e in active.get(code, [])
            if e["reason"] not in targets or e["published_at"] >= clear["published_at"]
        ]
    for events in active.values():
        if not events:
            continue
        explicit = [e for e in events if e["match"] != "prior_code_and_roster"]
        if not explicit:
            invalid = True
            continue
        first = min(e["available_at"] for e in explicit)
        valid = [e for e in events if e["available_at"] >= first]
        latest_event = max(valid, key=lambda x: (x["published_at"], x["available_at"]))
        hit = {**latest_event, "first_available_at": first, "asof": snapshot.isoformat()}
        # A corporate risk designation alone is not a trading suspension.
        # Only a dated issuer notice explicitly confirming a full-day halt
        # can suppress futile chart requests. Keep the halt independent of ST.
        if any(e.get("source") == "cninfo_reviewed" and (
            e.get("halt_day") == day or (
                e["published_at"][:10] == day and
                re.search(rf"(?<!\d)0?{checked.month}月0?{checked.day}日(?:全天停牌|停牌一天)", e["detail"])
            )
        ) for e in valid):
            hit["halt_day"] = day
        result["items"].append(hit)
    partial = stale or invalid or data["status"] == "partial"
    return {
        **result,
        "count": len(result["items"]),
        "asof": snapshot.isoformat(),
        "status": "partial" if partial else "ready",
        "stale": stale,
        "latest_received_at": latest.isoformat() if latest and latest <= snapshot else None,
        "reason": "公告清单时效不足，保留已知风险" if stale else "公告核验不完整" if partial else "",
    }


def screening(day: str, now: datetime) -> dict:
    """Read every time, retaining only same-day positive evidence on read errors.

    Async callers should use asyncio.to_thread. A valid snapshot replaces the
    whole previous result, including when the last warning was lifted. A cached
    empty result cannot be used to claim coverage during an outage.
    """
    global _last
    path = Path(
        os.getenv("GUANMAI_DISCLOSURE_PATH")
        or Path.home() / ".local/share/guanmai/health/disclosure-watch/current.json"
    )
    current = _read(path, day, now)
    checked = _stamp(current["checked_at"])
    if not checked or checked.date().isoformat() != day:
        return current
    with _lock:
        previous = _last[1] if _last and _last[0] == path and _last[1]["day"] == day else None
        prior = _stamp(previous["asof"]) if previous else None
        asof = _stamp(current["asof"])
        if prior and prior <= checked and (not asof or asof < prior):
            # Ignore a rolled-back file as well as transient read errors.
            if previous["items"]:
                return {
                    **deepcopy(previous),
                    "checked_at": current["checked_at"],
                    "status": "partial",
                    "stale": True,
                    "retained": True,
                    "reason": "公告清单读取失效，沿用当日上次可核风险",
                }
            if asof:
                return {
                    **current,
                    "status": "missing",
                    "items": [],
                    "count": 0,
                    "stale": True,
                    "reason": "公告清单时间倒退",
                }
        if asof and (not prior or asof >= prior):
            _last = (path, deepcopy(current))
    return current


def block_for(screening_dict, code, name=""):
    """Only an exact issuer match or an explicit risk designation can veto entry."""
    symbol = _code(code)
    if not symbol:
        return None
    if screening_dict.get("status") in ("ready", "partial"):
        for item in screening_dict["items"]:
            if item["code"] == symbol:
                return {
                    **item,
                    "checked_at": screening_dict.get("checked_at"),
                    "retained": bool(screening_dict.get("retained")),
                }
    normalized = "".join(str(name or "").split()).upper().replace("＊", "*")
    if _ST.search(normalized):
        return {
            "code": symbol,
            "name": name,
            "source": "security_name",
            "reason": "简称风险警示",
            "detail": "证券简称含 ST 或退市标记",
            "asof": screening_dict.get("asof"),
            "checked_at": screening_dict.get("checked_at"),
            "received_at": None,
            "available_at": None,
        }
    return None


def exclusions(snapshot, rows):
    """Narrow receipts to the codes actually checked for this prospective batch."""
    blocked = {}
    for row in rows:
        hit = block_for(snapshot, row.get("code"), row.get("name"))
        if hit:
            blocked[hit["code"]] = hit
    return {
        "asof": snapshot["checked_at"],
        "snapshot_asof": snapshot.get("asof"),
        "status": snapshot["status"],
        "reason": snapshot.get("reason", ""),
        "blocked": list(blocked.values()),
    }
