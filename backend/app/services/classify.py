"""Read-only display classification. Never import this from order or scoring code.

An industry lookup made after a market day is a present-day reference. It has
its own receipt clock, not the quote's clock. It cannot be used as historical
decision evidence. Only collectors publish day files; readers never go online.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime
import fcntl
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import tempfile

from app.services import ths_taxonomy
from app.services.data_evidence import SH, quote_time

CHECKS = ("sector_csrc_industry", "sector_concept_list", "sector_primary_list")
SOURCES = ("basic_stock_list", "youzi_auction_snapshot", "stockpool_limit_up",
           "stockpool_strong", *CHECKS)
UNKNOWN = "未分类"


def root():
    raw = Path(os.environ.get("GUANMAI_CHART_ROOT") or
               Path.home() / ".local/share/guanmai/warehouse/chart_bars")
    return Path(os.environ.get("GUANMAI_CLASSIFY_ROOT") or raw.parent / "derived")


def _day(day):
    return date.fromisoformat(str(day)).isoformat()


@lru_cache(maxsize=6)
def _load(path, inode, mtime):
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict) or not isinstance(result.get("stocks"), dict):
        raise ValueError("invalid classification file")
    return result


def _read(path):
    stat = path.stat()
    return _load(path, stat.st_ino, stat.st_mtime_ns)


def load_day(day):
    """The cached value is shared and must not be mutated by callers."""
    try:
        day = _day(day)
        data = _read(root() / "classify" / f"{day}.json")
        if data.get("day") == day:
            return data
    except (ValueError, OSError):
        pass
    return None


def overrides():
    try:
        return _read(root() / "classify_overrides.json")
    except FileNotFoundError:
        return {"stocks": {}, "gaps": {}}


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     prefix=".classify-", delete=False) as tmp:
        staging = Path(tmp.name)
        try:
            json.dump(data, tmp, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(staging, path)
        finally:
            staging.unlink(missing_ok=True)


def _code(row):
    code = str(row.get("code") or row.get("dm") or row.get("ts_code") or "").split(".")[0]
    return code if re.fullmatch(r"(?:00|30|60|68|43|83|87|88|92)\d{4}", code) else None


def _name(value):
    text = str(value or "").strip()
    return text if text not in {"", "未分类", "未归类", "未知", "其他未知", "-", "—"} else None


def _time(value):
    t = quote_time(value)
    return t.isoformat() if t else None


def resolve(code, *, local=None, override=None, pool=None, youzi=None,
            local_fit=None, bj_uncovered=False, gap=None):
    """Pick the first supported classification. A hot board alone is not membership.

    local_fit is opt-in only, with documented per-stock evidence and explicit
    labeling. Never use price direction alone. The 881 catalog currently
    covers the Beijing exchange, so exchange_rule is off by default.
    """
    chain = []

    def value(board, src, stamp=None, board_code=None):
        return dict(board=board, board_code=board_code, board_src=src,
                    fallback_chain=list(chain), board_as_of=stamp, reference_only=True)

    chain.append("override")
    if override and _name(override.get("board")) and override.get("evidence"):
        stamp = _time(override.get("fetched_at"))
        if stamp:
            src = "fuyao" if override.get("src") == "fuyao" else "override"
            return value(override["board"], src, stamp, override.get("board_code"))
    chain.append("ths_local")
    if local and _name(local.get("industry")):
        return value(local["industry"], "ths_local", local.get("industry_asof"), local.get("industry_code"))
    chain.append("pool_evidence")
    if pool and _name(pool.get("hy")):
        return value(pool["hy"], "pool_evidence", _time(pool.get("fetched_at")))
    chain.append("youzi")
    if youzi and _name(youzi.get("industry2")):
        return value(youzi["industry2"], "youzi", _time(youzi.get("uptime")))
    if bj_uncovered and code.startswith("92"):
        chain.append("exchange_rule")
        return value("北交所", "exchange_rule")
    chain.append("local_fit")
    if local_fit and _name(local_fit.get("board")) and local_fit.get("evidence") and _time(local_fit.get("fetched_at")):
        return value(local_fit["board"], "local_fit", _time(local_fit["fetched_at"]))
    return {**value(UNKNOWN, "unclassified"),
            "board_reason": ("官方未返回881行业，" if gap == "no_881" else "") +
                            "本地成员、当日池和竞价行业2均无有效归属"}


def _receipts(day, ev):
    result = {}
    for key in SOURCES:
        item = ev.get(key) or {}
        if item.get("status") not in ("ready", "local") or str(item.get("trade_date", day)) != day:
            continue
        payload = item.get("payload")
        if key == "youzi_auction_snapshot" and isinstance(payload, dict):
            payload = payload.get("rows")
        if isinstance(payload, list) and payload:
            result[key] = ([row for row in payload if isinstance(row, dict)],
                           _time(item.get("fetched_at")))
    return result


def universe(day, ev):
    data = _receipts(_day(day), ev)
    base = {_code(r): r for r in data.get("basic_stock_list", ([],))[0] if _code(r)}
    auction = {_code(r): r for r in data.get("youzi_auction_snapshot", ([],))[0]
               if _code(r) and (not r.get("uptime") or (_time(r["uptime"]) or "")[:10] == str(day))}
    return base, auction


def groups(rows):
    """Aggregate only the rows actually visible to the requested panel."""
    by_name = defaultdict(Counter)
    codes = {}
    for row in rows:
        name = row.get("board") or UNKNOWN
        by_name[name][row.get("board_src") or "unclassified"] += 1
        if row.get("board_code"):
            codes[name] = row["board_code"]
    return [dict(board=name, board_code=codes.get(name), count=sum(counts.values()),
                 source_counts=dict(counts)) for name, counts in sorted(
                     by_name.items(), key=lambda x: (-sum(x[1].values()), x[0]))]


def annotate(rows, day):
    """Attach classifications on a copy, preserving all raw/scored fields."""
    stocks = (load_day(day) or {}).get("stocks", {})
    ths = ths_taxonomy.load()["stocks"]
    try:
        extra = overrides()
    except (OSError, ValueError):
        extra = {"stocks": {}}
    output = []
    for row in rows:
        code = _code(row) or ""
        chosen = stocks.get(code)
        if not chosen:
            chosen = resolve(code, local=ths.get(code), override=extra["stocks"].get(code),
                             youzi=row if not row.get("uptime") or
                             (_time(row["uptime"]) or "")[:10] == str(day) else None,
                             gap=extra.get("gaps", {}).get(code))
        output.append({**row, **chosen})
    return output


def crosscheck(day, ev, taxonomy):
    """Independent catalog checks. Different taxonomies need not match by name."""
    data = _receipts(day, ev)
    names = {r["name"] for r in taxonomy.get("industries", [])}
    checks = {}
    for api in CHECKS:
        rows, stamp = data.get(api, ([], None))
        by_code = defaultdict(set)
        seen = set()
        for row in rows:
            name = _name(row.get("mc"))
            if name:
                seen.add(name)
                if row.get("dm"):
                    by_code[str(row["dm"])].add(name)
        conflict = {k: sorted(v) for k, v in by_code.items() if len(v) > 1}
        checks[api] = dict(rows=len(rows), names=len(seen), fetched_at=stamp,
                           exact_name_overlap=len(seen & names), ths_target=len(names),
                           id_conflicts=conflict if by_code else None,
                           status="received" if rows else "missing")
    return dict(day=day, checks=checks, reference_only=True,
                note="同名交集仅供核查，申万、证监会和概念不等于同花顺行业。无目录代码时冲突项不可计算。")


def build_day(day, ev, *, taxonomy, extra, now):
    day = _day(day)
    receipts = _receipts(day, ev)
    base, auction = universe(day, ev)
    pool = {}
    for key in ("stockpool_limit_up", "stockpool_strong"):
        rows, stamp = receipts.get(key, ([], None))
        for r in rows:
            if _code(r) and _name(r.get("hy")) and (not r.get("t") or (_time(r["t"]) or "")[:10] == day):
                pool.setdefault(_code(r), dict(hy=r["hy"], fetched_at=stamp))
    stocks = {}
    for code in sorted(base.keys() | auction.keys()):
        stocks[code] = resolve(code, local=taxonomy["stocks"].get(code), pool=pool.get(code),
            override=extra["stocks"].get(code), youzi=auction.get(code),
            gap=extra.get("gaps", {}).get(code))
    counts = Counter(r["board_src"] for r in stocks.values())
    unknown = [dict(code=c, name=base.get(c, {}).get("mc") or auction.get(c, {}).get("name"),
                    reason=r["board_reason"]) for c, r in stocks.items() if r["board_src"] == "unclassified"]
    stamps = [t for r in stocks.values() if (t := _time(r.get("board_as_of")))]
    stamps.extend(stamp for k, (_, stamp) in receipts.items() if stamp and k not in CHECKS)
    return dict(day=day, generated_at=now.astimezone(SH).isoformat(),
                as_of=max(stamps, default=None), src_chain=sorted(counts.keys() - {"unclassified"}),
                stocks=stocks, counts=dict(counts), groups=groups(stocks.values()),
                universe=dict(basic=len(base), auction=len(auction), union=len(stocks)),
                unclassified=unknown, reference_only=True,
                status="missing" if not stocks else "partial" if unknown else "ready",
                note="展示参考，含后补行业，不作为当时的交易依据。")


def publish_day(day, ev, *, report_dir=None):
    """Publish under a per-day lock, preserving good snapshots on partial refresh."""
    day = _day(day)
    directory = root() / "classify"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / f"{day}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = load_day(day)
        if existing and existing.get("closed"):
            return existing
        now = datetime.now(SH)
        taxonomy = ths_taxonomy.load()
        result = build_day(day, ev, taxonomy=taxonomy, extra=overrides(), now=now)
        if not result["stocks"] or (existing and not existing["stocks"].keys() <= result["stocks"].keys()):
            return existing or result
        result["closed"] = day < now.date().isoformat() or (
            day == now.date().isoformat() and now.strftime("%H:%M") >= "15:45")
        if report_dir is not None:
            _write(Path(report_dir) / f"classify_check_{day}.json", crosscheck(day, ev, taxonomy))
        _write(directory / f"{day}.json", result)
        return result
