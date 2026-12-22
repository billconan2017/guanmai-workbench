"""Read-only local media risk evidence. Never executes or changes a trading strategy.

collect(now) reads current Youzi packets and retained point-in-time versions.
The optional archive(now) is a separate explicit copy operation for the caller's scheduler.
All timestamps are Shanghai local time. A news item is not an exchange certificate.
"""

import fcntl
import gzip
import hashlib
import json
import os
import re
import tempfile
import zlib
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SH = ZoneInfo("Asia/Shanghai")
ROOT = Path.home() / ".local/share/guanmai/warehouse/derived/youzi"
HISTORY = Path.home() / ".local/share/guanmai/health/disclosure-watch/receipts"
LOOKBACK = 7
CODE = re.compile(r"(?<![0-9A-Za-z])([036489]\d{5})(?:[.](SH|SZ|BJ))?(?![0-9A-Za-z.])", re.IGNORECASE)
RISK_RE = re.compile(r"风险警示|停牌|复牌|终止上市|行政处罚|立案|撤销|撤除|解除")
THIRD = re.compile(
    r"控股股东|大股东|股东|实控人|实际控制人|高管|董事|子公司|参股|关联方|关联公司|被投资|控股公司|合作方|供应商|竞争对手|投资者|董监高"
)
NEGATIVE = re.compile(
    r"无需停牌|暂不|不予|不是|并非|不再|不涉及|不构成|不会|不存在|未曾|尚未|未被|未触及|未收到|未实施|无需|无须|从未|否认|澄清|辟谣|网传|谣言|传闻|误传|误报|系假|不实|假的|不属实|未经证实|是否|可能|或将|预计|拟申请|申请撤|拟撤|申请解除|申请复牌|问询|假如|假设|将不会|无风险|若|如果|如被|一旦|尚需|传言|传闻|据传|若未|风险提示公告|有望|避免|暂缓|不必|不适用|并未|并无|无此|[?？]"
)
RELEASE = re.compile(r"撤销|撤除|解除|取消|复牌|恢复交易|不再实施")
HARD = "其他风险警示"
STOP = "停牌"
DELIST = "退市风险警示"
RULES = (
    (DELIST, r"(?:被|将|已|继续|正式|起|遭|股票|简称|决定)(?:被|继续|正式|将被)*实施退市风险警示"),
    (HARD, r"(?:被|将|已|继续|正式|起|遭|股票|简称|决定)(?:被|继续|正式|将被)*实施其他风险警示"),
    ("终止上市", r"(?:收到.{0,12}终止上市决定书|决定终止.{0,8}上市|被终止上市|已终止上市)"),
    ("行政处罚事先告知", r"(?:收到|接到).{0,20}行政处罚事先告知书"),
    ("行政处罚决定", r"(?:收到|接到).{0,20}行政处罚决定书"),
    ("监管立案", r"(?:收到.{0,14}立案告知书|被(?:中国)?证监会立案(?:调查)?)"),
)


def dt(v):
    if isinstance(v, datetime):
        t = v
    else:
        if not isinstance(v, str) or len(v) < 16:
            return None
        try:
            t = datetime.fromisoformat(v)
        except ValueError:
            return None
    return t.astimezone(SH) if t.tzinfo else t.replace(tzinfo=SH)


def valid_day(s):
    try:
        return date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _load(path, now):
    try:
        raw = path.read_bytes()
        if path.suffix == ".gz":
            raw = gzip.decompress(raw)
            if not path.name.endswith(hashlib.sha256(raw).hexdigest()[:16] + ".json.gz"):
                return None
        x = json.loads(raw)
        if (
            not isinstance(x, dict)
            or x.get("source") != "youzi"
            or x.get("status") != "ready"
            or x.get("ok") != True
        ):
            return None
        rx = dt(x.get("fetched_at"))
        if not rx or not now - timedelta(days=LOOKBACK + 1) <= rx <= now:
            return None
        if not isinstance(x.get("rows"), list) or not x["rows"]:
            return None
        if x.get("source_api") not in ("news", "codes_个股"):
            return None
        return rx, x, raw
    except (OSError, EOFError, ValueError, UnicodeDecodeError, zlib.error):
        return None


def _files(now):
    yield ROOT / "codes_个股.json"
    for i in range(LOOKBACK):
        yield ROOT / "news" / ((now.date() - timedelta(days=i)).isoformat() + ".json")


def archive(now):
    """Explicit local receipt retention. No network, DB or service calls. Not called by collect()."""
    now = dt(now)
    if not now:
        raise ValueError("now required")
    HISTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = 0
    for p in _files(now):
        data = _load(p, now)
        if data is None:
            continue
        rx, x, raw = data
        name = (
            x["source_api"]
            + "_"
            + rx.isoformat()[:19].replace(":", "")
            + "_"
            + hashlib.sha256(raw).hexdigest()[:16]
            + ".json.gz"
        )
        dst = HISTORY / name
        if dst.exists():
            continue
        with tempfile.NamedTemporaryFile(dir=HISTORY, delete=False) as f:
            temp = Path(f.name)
            f.write(gzip.compress(raw, mtime=0))
            f.flush()
            os.fsync(f.fileno())
        try:
            try:
                os.link(temp, dst)
            except FileExistsError:
                continue
            saved += 1
        finally:
            temp.unlink(missing_ok=True)
    return saved


def _packets(now):
    seen = set()
    files = list(_files(now))
    for i in range(LOOKBACK + 2):
        d = (now.date() - timedelta(days=i)).isoformat()
        files.extend(HISTORY.glob("*_" + d + "T*.json.gz"))
    for f in files:
        result = _load(f, now)
        if not result:
            continue
        rx, x, raw = result
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        yield rx, x, digest


def _roster(packet, today):
    refs = defaultdict(set)
    if packet:
        for r in packet[1]["rows"]:
            if not isinstance(r, dict):
                continue
            symbol = str(r.get("code", "")).upper()
            name = str(r.get("name") or "").strip()
            if not name or not re.fullmatch(r"[036489]\d{5}[.](?:SH|SZ|BJ)", symbol):
                continue
            if r.get("start_date") and str(r["start_date"]) > today:
                continue
            if r.get("end_date") and str(r["end_date"]) < today:
                continue
            refs[name].add(symbol)
    return {k: next(iter(v)) for k, v in refs.items() if len(v) == 1}


def _subject(title, summary, by_name, prior):
    """Explicit ticker/name binding. A name alone can only corroborate an existing coded alert."""
    text = title + "。" + summary
    found = list(CODE.finditer(text))
    if len({m[1] for m in found}) > 1:
        return None
    if not found:
        hits = [
            (code, name)
            for code, name in prior.items()
            if name in title
            and by_name.get(name, "")[:6] == code
            and re.search(re.escape(name) + r"(?:发布)?公告(?:称|显示|披露|指出|，)", summary)
        ]
        return (*hits[0], "prior_code_and_roster") if len(hits) == 1 else None
    for m in found:
        code = m[1]
        ex = (m[2] or "").upper()
        pre = text[: m.start()].rstrip(" （(")
        # Reject $-coded indices, numbers in the middle of a sentence and inconsistent name/code pairs.
        candidates = [
            name
            for name, symbol in by_name.items()
            if symbol[:6] == code and pre.endswith(name) and name in title
        ]
        if candidates:
            name = max(candidates, key=len)
            if ex and by_name[name] != code + "." + ex:
                continue
            if not ex and text[m.start() - 1 : m.start()] not in ("（", "("):
                continue
        else:
            if not ex or text[m.start() - 1 : m.start()] not in ("（", "("):
                continue
            if not (
                (code[0] == "6" and ex == "SH")
                or (code[0] in "03" and ex == "SZ")
                or (code[0] in "489" and ex == "BJ")
            ):
                continue
            prefix = re.split(r"[。；：，、【】！\s]", pre)[-1]
            name = re.sub(r"^(?:\d+天)?\d+板", "", prefix)
            if not re.fullmatch(r"[*A-Za-z\u4e00-\u9fff]{2,10}", name) or name not in title:
                continue
            if by_name and by_name.get(name) != code + "." + ex:
                continue
        return code, name, "explicit_code" if ex else "code_with_roster"
    return None


def _halt_date(sentence, posted):
    found = re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日(?:开市起|起|开市|全天)?停牌", sentence)
    if found:
        try:
            return date(int(found[1] or posted.year), int(found[2]), int(found[3]))
        except ValueError:
            return None
    if "今日停牌" in sentence or "今天停牌" in sentence:
        return posted
    if "明日停牌" in sentence or "明天停牌" in sentence:
        return posted + timedelta(days=1)
    return None


def _classify(title, summary, name, posted, day):
    # A conservative article-level veto is preferred to incorrectly blacklisting another company.
    text = (title + "。" + re.sub(r"^【[^】]+】", "", summary)).replace(" ", "")
    # A separate statement about *not* meeting the compulsory delisting threshold
    # must not negate an explicit notice of a different risk designation.
    text = re.sub(r"[,，但]*(?:尚)?未触及(?:重大违法)?(?:强制)?退市(?:标准|情形|条件)", "。", text)
    if (
        NEGATIVE.search(text)
        or THIRD.search(title)
        or re.search(r"ETF|可转债|债券|基金|子公司|参股公司|控股股东|实控人", text)
    ):
        return None
    if re.search(r"复牌|撤销|解除|取消|撤除|恢复交易|不再实施", title) and not re.search(
        r"继续实施|将被实施", title
    ):
        if re.search(
            r"已撤销|获准撤销|获批撤销|撤销(?:其他|退市)?风险警示(?:$|[，。！]|后|并)|已解除风险警示",
            title,
        ):
            return "clear_risk", "风险警示解除"
        if re.search(r"今日复牌|已复牌|恢复交易|今日起复牌", title):
            return "clear_halt", "复牌"
        return None
    if RELEASE.search(text) and not re.search(r"复牌.{0,8}实施|停牌.{0,10}复牌", text):
        return None
    lines = re.split(r"[。；！\n]", text)
    verified = [
        v
        for v in lines
        if not THIRD.search(v)
        and (name in v or re.match(r"^(?:本公司|公司|该公司|股票|其股票|依据|经查)", v))
    ]
    risks = []
    for kind, pattern in RULES:
        if any(re.search(pattern, s) for s in verified):
            risks.append(kind)
    halt = None
    for v in verified:
        if not re.search(r"(?:今日|明日|今天|明天|\d日(?:开市起|起|开市|全天)?)停牌", v):
            continue
        target = _halt_date(v, posted)
        if target and target >= day:
            span = "一天" if re.search(r"停牌(?:一|1)天", v) else ""
            halt = f"{target.month}月{target.day}日停牌{span}"
    if not risks and not halt:
        return None
    detail = []
    if halt:
        detail.append(halt)
    for kind in risks:
        found = re.search(r"(\d{1,2}月\d{1,2}日)起实施" + kind, text)
        detail.append((found[1] + "起实施" if found else "") + kind)
    return (risks[0] if risks else STOP), "，".join(detail)


def reviewed_filings(now):
    """Read signed-off issuer receipts, not general news keywords or bare codes.

    The original document, reviewed ticker and time of local approval must
    agree. A publication date without a clock is never an admission time.
    """
    folder = HISTORY.parent / "verified-notices"
    if not folder.is_dir():
        return [], False
    verified, invalid = [], False
    for path in sorted(folder.glob("*.json")):
        try:
            row = json.loads(path.read_bytes())
            key = row["id"]
            if (not re.fullmatch(r"[0-9]{10}", key) or path.stem != key
                    or row["subject"] != "issuer" or row["source"] != "cninfo_reviewed"
                    or not re.fullmatch(r"[036489][0-9]{5}", row["code"])
                    or row["match"] != "explicit_code" or not row["name"].strip()
                    or row["reason"] not in ("监管立案", "面值退市风险提示", HARD, DELIST, STOP)
                    or not row["detail"].strip()):
                raise ValueError("invalid issuer")
            published, received, approved = (dt(row[k]) for k in
                                             ("published_at", "received_at", "available_at"))
            if not published <= received <= approved:
                raise ValueError("unverified timestamps")
            if approved > now or now.date() >= published.date() + timedelta(days=LOOKBACK):
                continue
            # A price-risk notice describes one session's consecutive closes.
            # Never mislabel it as ST or carry it into the next day.
            if row["reason"] == "面值退市风险提示" and now.date() != published.date():
                continue
            if row["reason"] == STOP and row.get("halt_day") != now.date().isoformat():
                continue
            if row.get("withdrawn_at") and dt(row["withdrawn_at"]) <= now:
                continue
            if (folder.parent / "issuer-withdrawals.json").is_file():
                if __package__:
                    from .issuer_watch import withdrawn
                else:
                    from issuer_watch import withdrawn
                if withdrawn(row, now, folder.parent):
                    continue
            link = f"https://static.cninfo.com.cn/finalpage/{published.date()}/{key}.PDF"
            if row["url"] != link:
                raise ValueError("document link mismatch")
            pdf = (folder / (key + ".PDF")).read_bytes()
            if not pdf.startswith(b"%PDF-") or hashlib.sha256(pdf).hexdigest() != row["sha256"]:
                raise ValueError("document checksum mismatch")
            verified.append(row)
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            invalid = True
    return verified, invalid


def collect(now: datetime) -> dict:
    """Return recently retained risk evidence visible as of now, never a clearance certificate."""
    now = dt(now)
    if not now:
        raise ValueError("now required")
    day = now.date()
    earliest = day - timedelta(days=LOOKBACK - 1)
    # Retained packets are full snapshots. Keep only relevant news revisions and
    # their earliest visible receipt in memory, not a week of full news arrays.
    rosters = []
    news_by_revision = {}
    days = {}
    last = None
    for rx, x, sha in _packets(now):
        if x["source_api"] == "codes_个股":
            rosters.append((rx, _roster((rx, x, sha), rx.date().isoformat())))
            continue
        if x["source_api"] != "news":
            continue
        d = valid_day(x.get("day"))
        if not d or not earliest <= d <= day:
            continue
        for r in x["rows"]:
            if not isinstance(r, dict):
                continue
            pub = dt(r.get("show_time"))
            if not pub or pub.date() != d or r.get("date") != d.isoformat() or pub > rx:
                continue
            title = str(r.get("title") or "").strip()
            body = str(r.get("summary") or "").strip()
            if not title:
                continue
            last = max(rx, last or rx)
            days[d.isoformat()] = max(days.get(d.isoformat(), ""), rx.isoformat())
            if not RISK_RE.search(title + body):
                continue
            uid = str(r.get("id") or "")
            key = (uid, pub, title, body)
            previous = news_by_revision.get(key)
            if previous is None or rx < previous[1]:
                news_by_revision[key] = (pub, rx, r, title, body, sha)
    news = news_by_revision.values()
    rosters.sort(key=lambda item: item[0])
    prior = {}
    active = defaultdict(list)
    releases = []
    for pub, rx, r, title, body, sha in sorted(news, key=lambda x: (x[0], x[1])):
        # Do not let a later name change rewrite earlier explicit code/name evidence.
        known = [(ts, names) for ts, names in rosters if ts <= rx]
        roster_at, by_name = known[-1] if known else (None, {})
        hit = _subject(title, body, by_name, prior)
        if not hit:
            continue
        code, name, method = hit
        match = _classify(title, body, name, pub.date(), day)
        if not match:
            continue
        reason, detail = match
        available_at = rx
        if method == "prior_code_and_roster":
            if not active.get(code) or not roster_at:
                continue
            available_at = max(rx, roster_at, dt(active[code][0]["available_at"]))
        item = {
            "code": code,
            "name": name,
            "reason": reason,
            "title": title,
            "detail": detail,
            "id": str(r.get("id") or ""),
            "published_at": pub.isoformat(),
            "received_at": rx.isoformat(),
            "available_at": available_at.isoformat(),
            "source": "youzi_news",
            "media": r.get("media"),
            "match": method,
            "sha256": sha,
        }
        if reason in ("clear_halt", "clear_risk"):
            clear = {STOP} if reason == "clear_halt" else {HARD, DELIST}
            active[code] = [s for s in active[code] if s["reason"] not in clear]
            releases.append(item)
            continue
        prior[code] = name
        active[code].append(item)
    filings, invalid_filing = reviewed_filings(now)
    for row in filings:
        if row["reason"] in (HARD, DELIST, STOP) and any(
            clear["code"] == row["code"]
            and clear["reason"] == ("clear_halt" if row["reason"] == STOP else "clear_risk")
            and dt(clear["published_at"]).date() > dt(row["published_at"]).date()
            for clear in releases
        ):
            continue
        active[row["code"]].append(row)
    items = []
    for code, events in sorted(active.items()):
        if not events:
            continue
        events.sort(key=lambda e: (e["published_at"], e["available_at"]))
        available = [e["available_at"] for e in events]
        items.append(
            {
                **events[-1],
                "first_available_at": min(available),
                "preopen_at": min(
                    (s for s in available if s < day.isoformat() + "T09:15:00"), default=None
                ),
                "intraday_at": min(
                    (
                        s
                        for s in available
                        if day.isoformat() + "T09:15:00" <= s <= day.isoformat() + "T15:00:00"
                    ),
                    default=None,
                ),
                "events": events,
            }
        )
    today = days.get(day.isoformat())
    return {
        "day": day.isoformat(),
        "asof": now.isoformat(),
        "status": (
            "missing"
            if not days and not filings
            else "ready"
            if not invalid_filing and today and now - dt(today) <= timedelta(minutes=20)
            else "partial"
        ),
        "items": items,
        "count": len(items),
        "coverage": days,
        "latest_received_at": last.isoformat() if last else None,
        "releases": releases,
        "source": "local_disclosures" if filings else "youzi_news",
        "reviewed_filings": len(filings),
        "invalid_filing": invalid_filing,
        "scope": "盘前与模拟入场核验，未命中不等于没有公告",
        "lookback_days": LOOKBACK,
    }


PUBLIC_FIELDS = (
    "code",
    "name",
    "reason",
    "detail",
    "published_at",
    "received_at",
    "first_available_at",
    "available_at",
)
OUTPUT = Path(__file__).resolve().parents[1] / "frontend/dist/assets/disclosure-watch.json"


def publish(now, destination=OUTPUT):
    """Publish only security status and dates. No news bodies, portfolios or vendor credentials."""
    # The local minute timer and the issuer scanner can finish in either order.
    directory = HISTORY.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            prior = json.loads((directory / "current.json").read_bytes())
            stamp = dt(prior.get("asof"))
            if stamp and dt(now) < stamp <= datetime.now(SH) and destination.exists():
                return json.loads(destination.read_bytes())
        except (ValueError, OSError, AttributeError, TypeError):
            pass
        return _publish(now, destination)


def _publish(now, destination):
    now = dt(now)
    archive(now)
    source = collect(now)
    rendered = {k: source[k] for k in ("day", "status", "asof", "latest_received_at")}
    rendered["items"] = [{k: item[k] for k in PUBLIC_FIELDS} for item in source["items"]]
    # The private receipt is authoritative. Never read the public presentation
    # file back into a candidate or simulated fill decision.
    _replace(HISTORY.parent / "current.json", source)
    _replace(destination, rendered)
    return rendered


def _replace(destination, body):
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, mode="w", encoding="utf-8", delete=False
    ) as handle:
        tmp = Path(handle.name)
        json.dump(body, handle, ensure_ascii=False, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.replace(tmp, destination)
    finally:
        tmp.unlink(missing_ok=True)



if __name__ == "__main__":
    os.umask(0o077)
    result = publish(datetime.now(SH))
    print(result["asof"], result["status"], "warnings", len(result["items"]))
