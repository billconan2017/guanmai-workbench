"""Financial news and trending topics collector. Only dated Eastmoney receipts enter the daily archive."""
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

def base_url(key):
    env_name = "FINANCE_BASE" if key == "FINANCE_TOKEN" else "HOT_BASE"
    base = os.environ.get(env_name, "").strip().rstrip("/")
    u = urlsplit(base)
    if (u.scheme != "https" or not u.hostname or u.username is not None
            or u.password is not None or u.path or u.query or u.fragment):
        raise ValueError(env_name + " must be an HTTPS origin")
    return base


SH = ZoneInfo("Asia/Shanghai")
ASSETS = Path(__file__).resolve().parents[1] / "frontend/dist/assets"
STATE = Path.home() / ".local/share/guanmai/nas-news"
COLUMNS = ["id", "date", "showTime", "mediaName", "title", "summary", "uniqueUrl"]


def clock():
    return datetime.now(SH)


def timestamp(value):
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(SH) if dt.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def fresh(value, now, seconds):
    dt = timestamp(value)
    return bool(dt and 0 <= (now - dt).total_seconds() <= seconds)


def healthy(source, now):
    interval = int(source.get("intervalSeconds") or 0)
    return (source.get("ok") is True and 0 < interval <= 300
            and fresh(source.get("lastSuccess"), now, max(180, interval * 3)))


def link(value):
    if not isinstance(value, str) or "\\" in value or any(c.isspace() for c in value):
        return ""
    try:
        u = urlsplit(value)
        return value if u.scheme in ("https", "http") and u.hostname and u.username is None else ""
    except ValueError:
        return ""


def atomic(path, body):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(body, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def articles(items, sources=None, now=None):
    rows, urls, titles = [], set(), set()
    for item in items:
        url = link(item.get("url"))
        title = str(item.get("title") or "").strip()
        if not title or not url or url in urls or title in titles:
            continue
        row = dict(title=title, url=url)
        if sources is not None:
            source = sources.get(item.get("source"))
            published = timestamp(item.get("publishedAt"))
            if not source or not published or published > now:
                continue
            row.update(time=published.isoformat(), media=item.get("publisher") or source["name"],
                       stale=not healthy(source, now))
        urls.add(url)
        titles.add(title)
        rows.append(row)
    return rows


def boards(data, now):
    result = []
    for b in data["boards"]:
        updated = timestamp(b.get("updatedAt"))
        items = articles(b.get("items") or [])
        stale = b.get("status") != "fresh" or not fresh(b.get("updatedAt"), now, 1800)
        result.append(dict(id=b["id"], title=b["title"], items=items, stale=stale or not items,
                           updated=updated.isoformat() if updated else None))
    if not any(b["items"] for b in result):
        raise ValueError("empty boards")
    return dict(boards=result, fetched=now.isoformat())


def finance(data, now):
    sources = data["sources"]
    rows = articles(data["items"], sources, now)
    if not rows:
        raise ValueError("empty finance")
    return dict(items=rows, fetched=now.isoformat(), total=len(sources),
                delayed=[s["name"] for s in sources.values() if not healthy(s, now)])


def daily(data, now, previous):
    from app.youzi import local_panels as lp

    day = now.date().isoformat()
    if (data.get("date") != day or data.get("columns") != COLUMNS
            or not healthy(data["sourceStatus"], now) or not data["data"]):
        raise ValueError("unverified daily")
    rows = lp.mkt.normalize_news([dict(zip(COLUMNS, v, strict=True)) for v in data["data"]])
    ids = {r["id"] for r in rows}
    if len(ids) != len(rows) or any(not i.isdigit() for i in ids):
        raise ValueError("bad ids")
    for row in rows:
        if not (urlsplit(link(row["url"])).hostname or "").endswith(".eastmoney.com"):
            raise ValueError("unexpected news URL")
    if previous and not ids.issuperset(r["id"] for r in previous["rows"]):
        raise ValueError("partial daily snapshot")
    packet = lp._prepare("news", dict(ok=True, status="ready", rows=rows), now, day)
    if not packet or packet["count"] != len(rows):
        raise ValueError("invalid date or publication time")
    # source identifies the existing Youzi-compatible receipt schema for disclosure_watch.
    # provider and src_chain identify the actual data origin.
    packet.update(provider="nas_finance", src_chain=["nas_finance", "eastmoney", "news"],
                  upstream_success=data["sourceStatus"]["lastSuccess"])
    return packet


def fetch(client, key, path, **params):
    gate = STATE / (key + ".json")
    if gate.exists() and clock().timestamp() < json.loads(gate.read_text())["until"]:
        return None
    response = client.get(base_url(key) + path, params=params, headers={"X-API-Key": os.environ[key]})
    if response.status_code == 429:
        retry = response.headers.get("Retry-After", "")
        delay = max(120, int(retry) if retry.isdigit() else 0)
        atomic(gate, dict(until=clock().timestamp() + delay))
    response.raise_for_status()
    return response.json()


def collect_daily(client):
    from app.youzi import local_panels as lp

    now = clock()
    day = now.date().isoformat()
    prior = lp._read("news", day)
    if prior and prior.get("provider") == "nas_finance" and fresh(prior["fetched_at"], now, 270):
        return
    data = fetch(client, "FINANCE_TOKEN", "/api_ywjh_news_dc/", date=day)
    if data is None:
        return
    received = clock()
    if day != received.date().isoformat():
        return
    packet = daily(data, received, lp._read("news", day))
    lp._write("news", packet, day)
    print("nas daily", day, packet["count"])


def main():
    failed = False
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
        for name, token, path, params, transform in [
            ("daily", None, None, None, None),
            ("finance", "FINANCE_TOKEN", "/v1/finance", dict(sort="published", limit=120), finance),
            ("boards", "HOT_TOKEN", "/v1/boards", dict(limit=8), boards),
        ]:
            try:
                if name == "daily":
                    collect_daily(client)
                    continue
                data = fetch(client, token, path, **params)
                if data is not None:
                    atomic(ASSETS / ("nas-" + name + ".json"), transform(data, clock()))
            except Exception as exc:
                failed = True
                # Never log request headers, credentials, error bodies or news content.
                print("nas", name, type(exc).__name__, getattr(getattr(exc, "response", None), "status_code", ""))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

