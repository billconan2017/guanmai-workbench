"""Scheduled public CNInfo issuer check. No order, strategy or account dependencies.

The portal labels publication *days*, not receipt times. Files, parsed observations
and the final per-symbol scan are three separate clocks. Only positive evidence
goes to verified-notices. A successful scan describes the bounded search below,
never an unrestricted clearance certificate.
"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SH = ZoneInfo("Asia/Shanghai")
PORTAL = "https://www.cninfo.com.cn/"
STATIC = "https://static.cninfo.com.cn/"
WINDOW = 7
MIN_INTERVAL = 120
GAP = .45
HEADLINES = re.compile("立案|行政处罚|风险警示|风险提示|异常波动|停复牌|停牌|复牌|终止上市|结案|终止调查|低于1元")
IDENTITY = re.compile(r"(?:证券|股票)代码[:：]?(\d{6})(?!\d)")
NEGATIVE = re.compile("尚未收到|不构成|不存在|未被|未收到|未触及|不涉及|并未|无需|无须|避免|如被|若被|可能被|是否|假如|传闻|辟谣|澄清")
INVEST, PRICE, ST, STAR, HALT = "监管立案", "面值退市风险提示", "其他风险警示", "退市风险警示", "停牌"


def _now():
    return datetime.now(SH)


def _stamp(s):
    dt = datetime.fromisoformat(s)
    if not dt.tzinfo:
        raise ValueError("missing_timezone")
    return dt.astimezone(SH)


def _norm(s):
    return "".join(unicodedata.normalize("NFKC", str(s or "")).split())


def _name(s):
    return re.sub(r"-(?:U|W|UW)$", "", _norm(s).upper())


def _same_issuer(label, canonical):
    # Same exchange code already matched. XD/XR/DR may truncate one Chinese
    # character in the day roster. Never treat ST/*ST as a display prefix.
    label, canonical = _name(label), _name(canonical)
    return label == canonical or (
        label[:2] in ("XD","XR","DR") and len(label[2:]) >= 3
        and label[2:] in (canonical, canonical[:-1])
    )


def _supplement(item, batch):
    # An image-only reply from a shareholder is not an issuer declaration.
    # Treat it only as a supplement when the issuer's own filing is present
    # in the same scan. The primary must still pass PDF identity validation.
    return (item["title"] == "《关于公司股票交易异常波动的征询函》的回函" and
            any(r["code"]==item["code"] and r["date"]==item["date"]
                and r["title"]=="股票交易异常波动公告" for r in batch))


def _read(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


def _save(path, obj, *, exclusive=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(obj if isinstance(obj, bytes) else json.dumps(
                obj, ensure_ascii=False, sort_keys=True).encode())
            f.flush()
            os.fsync(f.fileno())
            if exclusive:
                os.link(tmp, path)
            else:
                os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _digest(pdf):
    if not pdf.startswith(b"%PDF-"):
        raise ValueError("invalid_pdf")
    return hashlib.sha256(pdf).hexdigest()


def _link(day, key):
    return STATIC + f"finalpage/{day}/{key}.PDF"


def withdrawn(row, now, root):
    """Honor a *later*, hash-bound revocation without mutating manual receipts."""
    try:
        release = _read(Path(root) / "issuer-withdrawals.json").get(row["id"])
        if not release:
            return False
        key = release["release_id"]
        stamp = _stamp(release["withdrawn_at"])
        pub = date.fromisoformat(release["date"])
        return (
            release["code"] == row["code"] and release["reason"] == row["reason"]
            and release["original_sha256"] == row["sha256"]
            and bool(re.fullmatch("[0-9]{10}", key))
            and _stamp(row["published_at"]).date() < pub <= stamp.date()
            and _stamp(row["available_at"]) <= stamp <= now
            and release["url"] == _link(pub, key)
            and release["sha256"] == _digest(
                (Path(root) / "issuer-docs" / (key + ".PDF")).read_bytes())
        )
    except (TypeError, ValueError, OSError, KeyError, AttributeError):
        return False


def _text(pdf):
    text = subprocess.run(["pdftotext", "-raw", "-", "-"], input=pdf,
                          capture_output=True, check=True, timeout=8).stdout
    return _norm(text.decode())


def _effective_release(clauses, reason, day):
    # A statement about tomorrow's removal cannot lift today's veto.
    stamp = r"(\d{4})年(\d{1,2})月(\d{1,2})日"
    for sentence in clauses:
        for pattern in (stamp + r"(?:\(星期.\))?(?:开市)?起撤销" + reason,
                        "撤销" + reason + r"的起始日(?:期)?[:为自]{0,3}" + stamp):
            hit = re.search(pattern, sentence)
            if hit and date(*map(int, hit.groups())) <= day:
                return True
    return False


def _classify(title, text, day):
    """Only assertions about the security/issuer qualify; no hit on boilerplate."""
    risks, clear = {}, set()
    title = _norm(title)
    clauses = [s for s in re.split(r"[。;!?]", text) if not NEGATIVE.search(s)]
    if "其他风险警示" in title or "退市风险警示" in title:
        for reason in (STAR, ST):
            if reason not in title:
                continue
            if re.search("撤销.{0,8}" + reason, title) and not re.search("申请|拟撤|进展", title):
                if _effective_release(clauses, reason, day):
                    clear.add(reason)
            elif (re.search("(?:继续)?实施" + reason, title)
                  and not re.search("可能|拟实施|风险提示|申请|撤销", title)
                  and any(re.search("公司股票.{0,8}实施" + reason + "|实施" + reason + "的起始日", s)
                          for s in clauses)):
                risks[reason] = "发行人公告确认实施" + reason
    if "停牌" in title and "复牌" not in title and "可能" not in title:
        stamp = f"{day.year}年0?{day.month}月0?{day.day}日"
        halt = (r"(?:公司股票.{0,12}" + stamp
                + r"(?:\(星期.\))?(?:开市起)?停牌(?:一天|1天|全天)|停牌日期为" + stamp + ")")
        if any(re.search(halt, s) for s in clauses):
            risks[HALT] = f"{day.month}月{day.day}日停牌一天"
    if any(re.search("公司股票收盘价(?:格)?(?:首次|已(?:经)?连续[一二三四五六七八九十百0-9]+个交易日均?)低于1元", s)
           for s in clauses) and "终止上市" in text:
        risks[PRICE] = "公司公告提示连续低价或首次低于1元的终止上市风险，尚非终止决定"
    if ("非本公司事项" not in title and "非公司事项" not in title
            and "与公司无关" not in text and "行政处罚" not in title
            and "调查完毕" not in text and "结案通知书" not in text):
        if any(re.search(
                r"(?:中国证监会|中国证券监督管理委员会(?:\(以下简称“中国证监会”\))?)"
                r"(?:于.{1,13}日)?决定对(?:本)?公司(?:立案|与.{1,24}立案|、.{1,48}立案)", s)
                for s in clauses):
            risks[INVEST] = "证监会对上市公司主体立案，未认定为处罚决定"
    if re.search("结案|终止调查|行政处罚决定书", title) and not re.search("非公司|非本公司|拟|申请|事先", title):
        if any(re.search(r"(?:本)?公司(?:于.{1,12}日)?(?:收到|接到).{0,40}(?:结案通知书|终止调查决定书)", s)
               for s in clauses) and "证监" in text:
            clear.add(INVEST)
    return risks, clear


class _Network:
    def __init__(self, client):
        self.client = client
        self.calls = self.pdfs = 0
        self.last = 0

    def get(self, url, form=None):
        time.sleep(max(0, GAP - (time.monotonic() - self.last)))
        self.calls += 1
        self.last = time.monotonic()
        binary = url.startswith(STATIC)
        self.pdfs += int(binary)
        with self.client.stream("POST" if form else "GET", url, data=form) as res:
            res.raise_for_status()
            raw = bytearray()
            for piece in res.iter_bytes():
                raw.extend(piece)
                if len(raw) > 12 * 1024 * 1024:
                    raise ValueError("oversized_response")
        return bytes(raw) if binary else json.loads(raw)


def _directory(net, batch, start, day):
    form = {"pageSize": "30", "column": "szse", "tabName": "fulltext",
            "stock": ";".join(c + "," + oid for c, oid in batch.items()),
            "searchkey": "", "seDate": f"{start}~{day}", "isHLtitle": "false"}
    seen = {}
    total = None
    for page in range(1, 11):
        result = net.get(PORTAL + "new/hisAnnouncement/query", dict(form, pageNum=str(page)))
        n = result["totalAnnouncement"]
        if type(n) is not int or n < 0 or total not in (None, n):
            raise ValueError("directory_changed")
        total = n
        for item in result["announcements"] or []:
            code, key = item["secCode"], item["announcementId"]
            d = datetime.fromtimestamp(int(item["announcementTime"]) / 1000, SH).date()
            if (code not in batch or not re.fullmatch("[0-9]{10}", key)
                    or not start <= d <= day or not item["announcementTitle"]
                    or STATIC + item["adjunctUrl"] != _link(d, key)):
                raise ValueError("bad_directory_entry")
            seen[key] = dict(code=code, id=key, name=item["secName"],
                             title=item["announcementTitle"], date=str(d))
        if len(seen) == n:
            return seen
    raise ValueError("incomplete_pages")


def _document(net, document, root, cache):
    key = document["id"]
    prior = cache.get(key)
    path = root / "issuer-docs" / (key + ".PDF")
    if prior and prior["document"] == document and path.is_file():
        if _digest(path.read_bytes()) == prior["sha256"]:
            return
    raw = net.get(_link(document["date"], key))
    rx = _now()
    sha = _digest(raw)
    if prior and sha != prior["sha256"]:
        raise ValueError("document_changed")
    text = _text(raw)
    if not text or set(IDENTITY.findall(text[:400])) != {document["code"]}:
        raise ValueError("issuer_identity_unverified")
    published = date.fromisoformat(document["date"])
    if published > rx.date():
        raise ValueError("future_document")
    # Keep the text locally for rechecking day-bound halts. Never assign yesterday's
    # receipt to a changed file. Reuse the earliest verified document by hash.
    _save(path, raw)
    cache[key] = dict(document=document, received_at=prior["received_at"] if prior else rx.isoformat(),
                      sha256=sha, text=text[:120000], verified_at=_now().isoformat())


def _active(row, at, root):
    pub = _stamp(row["published_at"])
    return (pub <= _stamp(row["received_at"]) <= _stamp(row["available_at"]) <= at
            and (at.date() - pub.date()).days < WINDOW
            and (row["reason"] != PRICE or pub.date() == at.date())
            and (row["reason"] != HALT or row.get("halt_day") == str(at.date()))
            and not (row.get("withdrawn_at") and _stamp(row["withdrawn_at"]) <= at)
            and not withdrawn(row, at, root))


def _apply(root, code, name, day, cache, existing, status):
    """One decision per reason, adjudicated only after a complete batch for code."""
    choices, clears = {}, {}
    withdrawals = _read(root / "issuer-withdrawals.json")
    cutoff = str(day - timedelta(days=WINDOW - 1))
    for key, entry in cache.items():
        d = entry["document"]
        if d["code"] != code or not cutoff <= d["date"] <= str(day):
            continue
        if not _same_issuer(name, d["name"]):
            raise ValueError("issuer_name_changed")
        proof = root / "issuer-docs" / (key + ".PDF")
        if (_digest(proof.read_bytes()) != entry["sha256"]
                or set(IDENTITY.findall(entry["text"][:400])) != {code}):
            raise ValueError("document_changed")
        risks, clear = _classify(d["title"], entry["text"], day)
        if "行政处罚" in d["title"] and not re.search("非本公司|非公司", d["title"]):
            status["warnings"].append(dict(code=code, id=key, title=d["title"],
                                            url=_link(d["date"], key),
                                            received_at=entry["received_at"]))
        for reason in clear:
            if d["date"] > clears.get(reason, ("",))[0]:
                clears[reason] = d["date"], key
        if PRICE in risks and d["date"] != str(day):
            risks.pop(PRICE)
        if HALT in risks and len(risks) > 1:
            for kind in risks.keys() - {HALT}:
                risks[kind] += "，" + risks[HALT]
            risks.pop(HALT)  # One document, one receipt. Preserve the lasting designation.
        for reason, detail in risks.items():
            if (d["date"], key) > choices.get(reason, ("", ""))[:2]:
                choices[reason] = d["date"], key, detail
    now = _now()
    if now.date() != day:
        raise ValueError("day_rollover")
    present = set()
    for row in existing:
        if row["code"] != code:
            continue
        reason = row["reason"]
        if not _active(row, now, root):
            continue
        if reason in clears and clears[reason][0] > row["published_at"][:10]:
            date_, key = clears[reason]
            if row["id"] not in withdrawals:
                withdrawals[row["id"]] = dict(
                    code=code, reason=reason, original_sha256=row["sha256"], release_id=key,
                    url=_link(date_, key), date=date_, sha256=cache[key]["sha256"],
                    withdrawn_at=now.isoformat())
                _save(root / "issuer-withdrawals.json", withdrawals)
                status["withdrawn_ids"].append(row["id"])
        else:
            present.add(reason)
    for reason, (date_, key, detail) in choices.items():
        if reason in present or clears.get(reason, ("",))[0] >= date_:
            continue
        # A reviewed receipt, even withdrawn, owns its immutable ID for good.
        # No replay or alternate title can predate a manual decision.
        if any(x["code"] == code and x["reason"] == reason
               and (x["published_at"][:10] >= date_ or _stamp(x["available_at"]) > now)
               for x in existing):
            continue
        folder = root / "verified-notices"
        entry = cache[key]
        path = folder / (key + ".json")
        if key in withdrawals or path.exists():
            continue
        pdf = (root / "issuer-docs" / (key + ".PDF")).read_bytes()
        if _digest(pdf) != entry["sha256"]:
            raise ValueError("document_changed")
        target = path.with_suffix(".PDF")
        if not target.exists():
            _save(target, pdf, exclusive=True)
        elif _digest(target.read_bytes()) != entry["sha256"]:
            raise ValueError("existing_document_conflict")
        approval = _now()
        if approval < _stamp(entry["received_at"]) or approval.date() != day:
            raise ValueError("clock_discontinuity")
        row = dict(code=code, name=name, id=key, reason=reason, detail=detail,
                   source="cninfo_reviewed", subject="issuer", match="explicit_code",
                   published_at=date_ + "T00:00:00+08:00", publication_precision="day",
                   received_at=entry["received_at"], available_at=approval.isoformat(),
                   sha256=entry["sha256"], url=_link(date_, key),
                   title=entry["document"]["title"], verifier="issuer_watch_v1")
        if reason == HALT:
            row["halt_day"] = str(day)
        _save(path, row, exclusive=True)
        existing.append(row)
        status["new_ids"].append(key)


def _roster(net, root, day):
    path = root / "issuer-roster.json"
    previous = _read(path)
    if previous.get("day") == str(day):
        return previous["items"]
    stocks = net.get(PORTAL + "new/data/szse_stock.json")["stockList"]
    identifiers = {s["code"]: [s["orgId"], s["zwjc"]] for s in stocks
                   if s["category"] == "A股" and re.fullmatch("[a-zA-Z0-9]+", s["orgId"])}
    if not identifiers:
        raise ValueError("empty_issuer_directory")
    _save(path, dict(day=str(day), items=identifiers, received_at=_now().isoformat()))
    return identifiers


def _scan(net, root, codes, due, day, state, existing, status):
    roster = _roster(net, root, day)
    valid = []
    errors = status["errors_by_code"]
    for code in due:
        if code not in roster or not codes[code] or not _same_issuer(codes[code],roster[code][1]):
            errors[code] = "unmatched_roster"
        else:
            valid.append(code)
    cache = state["documents"]
    for offset in range(0, len(valid), 15):
        batch = valid[offset:offset + 15]
        earliest = day - timedelta(days=WINDOW - 1)
        # New/unverified tickers get the full window. Subsequent scans overlap
        # yesterday to catch late evening or revised prior-session notices.
        start = max(earliest, min(
            _stamp(state["success"][c]).date() - timedelta(days=1)
            if c in state["success"] else earliest for c in batch))
        entries = _directory(net, {c: roster[c][0] for c in batch}, start, day)
        status["announcements"] += len(entries)
        for code in batch:
            try:
                for item in entries.values():
                    if item["code"] == code and HEADLINES.search(item["title"]):
                        if _supplement(item, entries.values()):
                            status["warnings"].append(dict(code=code, id=item["id"],
                                title=item["title"], kind="supplement_only",
                                url=_link(item["date"], item["id"])))
                            continue
                        _document(net, item, root, cache)
                _apply(root, code, codes[code], day, cache, existing, status)
                state["success"][code] = _now().isoformat()
                state["names"][code] = codes[code]
                state["failed"].pop(code, None)
            except (ValueError, subprocess.SubprocessError, FileNotFoundError) as exc:
                errors[code] = _error(exc)
        _save(root / "issuer-cache.json", state)


def _error(exc):
    # Do not persist request objects, credentials or arbitrary response bodies.
    if getattr(exc, "response", None) is not None:
        return f"http_{exc.response.status_code}"
    if type(exc) is ValueError and re.fullmatch("[a-z_]+", str(exc)):
        return str(exc)
    return type(exc).__name__


def refresh(codes: dict[str, str], now: datetime, root: Path) -> dict:
    """Synchronous, serialized, bounded work; call outside the HTTP/decision loop."""
    if now.tzinfo is None:
        raise ValueError("timezone_required")
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "issuer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _refresh(codes, now.astimezone(SH), root)


def _refresh(codes, now, root):
    day = now.date()
    status = dict(day=str(day), requested=len(codes), errors_by_code={}, warnings=[],
                  announcements=0, new_ids=[], withdrawn_ids=[], requests=0, pdf_downloads=0)
    state_file = root / "issuer-cache.json"
    success, existing = {}, []
    net = None
    retry = 0
    errors = status["errors_by_code"]
    try:
        state = _read(state_file)
        for k in ("success", "names", "failed", "documents"):
            state.setdefault(k, {})
        for value in state["success"].values():
            _stamp(value)
        success = state["success"]
        state["documents"] = {k: row for k, row in state["documents"].items()
                              if row["document"]["date"] >= str(day - timedelta(days=WINDOW - 1))}
        for key, entry in state["documents"].items():
            if not re.fullmatch("[0-9]{10}", key) or key != entry["document"]["id"]:
                raise ValueError("invalid_cache_key")
        for path in sorted((root / "verified-notices").glob("*.json")):
            row = _read(path)
            if row["code"] in codes:
                pub = _stamp(row["published_at"])
                if (day - pub.date()).days >= WINDOW:
                    continue
                if (not pub <= _stamp(row["received_at"]) <= _stamp(row["available_at"])
                        or row["source"] != "cninfo_reviewed" or row["subject"] != "issuer"
                        or row["url"] != _link(pub.date(), row["id"])):
                    raise ValueError("receipt_invalid")
                if row["id"] != path.stem or _digest(path.with_suffix(".PDF").read_bytes()) != row["sha256"]:
                    raise ValueError("receipt_invalid")
                existing.append(row)
        clock = _now()
        if day != clock.date() or now > clock + timedelta(seconds=5):
            raise ValueError("wrong_clock")
        due = []
        for code, name in codes.items():
            if not re.fullmatch(r"[036489][0-9]{5}", code) or not _name(name):
                errors[code] = "invalid_identity"
                continue
            if code in state["failed"] and _stamp(state["failed"][code]["next"]) > clock:
                fail = state["failed"][code]
                errors[code] = fail["error"]
                retry = max(retry, int((_stamp(fail["next"]) - clock).total_seconds()) + 1)
                continue
            if code in success and code not in state["failed"] and state["names"].get(code) == name:
                prev = _stamp(success[code])
                if prev.date() == day and 0 <= (clock-prev).total_seconds() < MIN_INTERVAL:
                    status["warnings"].extend(state.get("warnings", {}).get(code, []))
                    continue
            due.append(code)
        if due and state.get("cooldown") and _stamp(state["cooldown"]) > clock:
            retry = int((_stamp(state["cooldown"]) - clock).total_seconds()) + 1
            errors.update(dict.fromkeys(due, "rate_limited"))
        elif due:
            prior_success = success.copy()
            try:
                import httpx
                with httpx.Client(timeout=8, headers={"Referer": PORTAL + "new/commonUrl/pageOfSearch?url=disclosure/list/search"}) as client:
                    net = _Network(client)
                    _scan(net, root, codes, due[:360], day, state, existing, status)
                errors.update(dict.fromkeys(due[360:], "batch_limit"))
            except Exception as exc:
                reason = _error(exc)
                if reason in ("http_429", "http_403"):
                    state["cooldown"] = (_now() + timedelta(seconds=300)).isoformat()
                for code in due:
                    if success.get(code) == prior_success.get(code):
                        errors.setdefault(code, reason)
            for code in set(errors).intersection(due):
                times = state["failed"].get(code, {}).get("attempts", 0) + 1
                pause = min(900, 60 * 2**min(times-1, 4))
                if errors[code] in ("http_429", "http_403"):
                    pause = max(300, pause)
                retry = max(retry, pause)
                state["failed"][code] = dict(next=(_now() + timedelta(seconds=pause)).isoformat(),
                                              error=errors[code], attempts=times)
        state["warnings"] = {c: [r for r in status["warnings"] if r["code"] == c]
                             for c in codes if c not in errors}
        _save(state_file, state)
    except Exception as exc:
        errors.update(dict.fromkeys(codes, _error(exc)))
    at = _now()
    if net:
        status.update(requests=net.calls, pdf_downloads=net.pdfs)
    good = {c: success[c] for c in codes if c not in errors and c in success
            and at.date() == day and _stamp(success[c]).date() == day and _stamp(success[c]) <= at}
    status.update(asof=at.isoformat(), checked_at_by_code=good, checked=len(good),
                  pending=len(codes)-len(good), pending_codes=sorted(set(codes)-set(good)),
                  checked_codes=sorted(good), retry_after=retry, errors=sorted(set(errors.values())),
                  last_success_by_code={c: success[c] for c in codes if c in success},
                  active_codes=sorted({r["code"] for r in existing if _active(r, at, root)}),
                  status="missing" if not good else "partial" if len(good) != len(codes) else "ready")
    _save(root / "issuer-status.json", status)
    return status
