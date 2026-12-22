"""Local Youzi read models. Network calls belong to collect(), not API handlers.

The existing daily jobs already own wb_evidence. News and reference directories
use independent atomic files. They never become inputs to account decisions.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

from app.services import breadth, derive
from app.services.data_evidence import SH, quote_time
from app.youzi import market as mkt

log = logging.getLogger(__name__)
DAY_API = "youzi_daily_kline"
_news_queue = OrderedDict()
_last_attempt = {}


def now():
    return datetime.now(SH)


def _root():
    return derive.DERIVED / "youzi"


def _missing(day, api, reason, **more):
    return dict(ok=False, status="missing", day=day, src_chain=["youzi", api],
                source="youzi", source_api=api, as_of=None, fetched_at=None,
                rows=[], summary=None, reason=reason, cached=True, **more)


def _day_view(archive, day, api, kind=None):
    rows = (archive or {}).get("rows")
    if not isinstance(rows,list) or not rows:
        return _missing(day, api, f"{day} 暂无本地归档", kind=kind)
    if archive.get("source_date") not in (None, day) or any(
            not isinstance(r,dict) or r.get("date") != day for r in rows):
        return _missing(day, api, f"{day} 归档日期不一致，等待核验", kind=kind)
    # The receipt can arrive overnight. Never substitute it for a dated quote.
    stamp = max((t for r in rows if (t:=quote_time(r.get("uptime") or r.get("update_time")))
                 and t.date().isoformat() == day), default=None)
    body = dict(ok=True, source="youzi", source_api=api, status="ready", day=day,
                as_of=stamp.isoformat() if stamp else day, src_chain=["youzi", api],
                source_date=day, fetched_at=archive.get("fetched_at"), rows=rows,
                count=len(rows), cached=True)
    if api == DAY_API:
        summary = mkt.market_daily_summary(rows)
        # The quote universe, not the auxiliary daily-list size, owns breadth.
        market = derive.read_json("breadth", day)
        if (isinstance(market,dict) and market.get("day") == day and market.get("pool_total")
                and all(market.get(k) is not None for k in ("up","down","flat"))):
            body["src_chain"].append("breadth")
        else:
            market = breadth.from_rows([dict(code=r.get("code"),pct=r.get("pct"),
                price=0 if r.get("is_paused") else r.get("close")) for r in rows], day, as_of=day)
        summary.update({k:market.get(k) for k in ("up","down","flat","pool_total")})
        summary["breadth_as_of"] = market.get("as_of")
        summary["breadth_source"] = "breadth" if "breadth" in body["src_chain"] else "youzi"
        body["summary"] = summary
        return mkt.attach_rankings(body)
    rejected = archive.get('rejected') or {}
    body['rejected'] = rejected
    body['coverage_status'] = 'partial' if any(k!='duplicate' and n for k,n in rejected.items()) else 'ready'
    if api == mkt.FUND_DAILY_ARCHIVE_API:
        body["summary"] = mkt.fund_daily_summary(rows)
    else:
        body.update(kind=kind, summary=mkt.sector_fund_summary(rows))
    return body


async def _read_day(day, api, kind=None):
    stored = await mkt._read_archive(day, api)
    return await asyncio.to_thread(_day_view, stored, day, api, kind)


async def market_daily(day):
    return await _read_day(day, DAY_API)


async def fund_daily(day):
    return await _read_day(day, mkt.FUND_DAILY_ARCHIVE_API)


async def sector_fund(kind, day):
    return await _read_day(day, mkt.SECTOR_FUND_ARCHIVE_API[kind], kind)


async def industry_map():
    """Last published local 881 directory, dated independently of today's clock."""
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError
    from app.database import engine
    api = mkt.SECTOR_FUND_ARCHIVE_API["industry"]
    try:
        async with engine.connect() as connection:
            day = await connection.scalar(text("""SELECT max(trade_date) FROM wb_evidence
                WHERE api=:api AND trade_date<=:today AND status IN ('ready','local')"""),
                dict(api=api,today=now().date().isoformat()))
    except (OSError, TimeoutError, SQLAlchemyError):
        day = None
    if not day:
        return _missing(None,api,"本地行业目录尚未归档",count=0,map={})
    body = await sector_fund("industry",str(day))
    mapping = {r["name"]:str(r["code"]) for r in body.pop("rows")
               if r.get("name") and re.fullmatch(r"881\d{3}",str(r.get("code")))}
    if not mapping:
        return _missing(str(day),api,"本地行业代码待核验",count=0,map={})
    body.pop("summary",None)
    return dict(body,map=mapping,count=len(mapping))


async def limit_prices(day):
    body = await market_daily(day)
    prices = {r["code"]:{k:r.get(k) for k in ("high_limit","low_limit","prev_close","is_paused","is_st")}
              for r in body.pop("rows") if r.get("code")}
    body.pop("rankings", None)
    body.pop("summary", None)
    return dict(body, count=len(prices), prices=prices)


def _path(api, day=None):
    if api == "news":
        return _root() / "news" / (date.fromisoformat(day).isoformat() + ".json")
    if api != "trading_days" and api not in {"codes_" + ty for ty in mkt.CODE_NAME_TYPES}:
        raise ValueError("unsupported reference")
    return _root() / (api + ".json")


def _read(api, day=None):
    try:
        data = json.loads(_path(api, day).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("source_api") != api or not data.get("ok")
            or not quote_time(data.get("fetched_at"))):
        return None
    if api == "news" and (data.get("day") != day or not data.get("rows") or any(
            not isinstance(row,dict) or row.get("date") != day for row in data["rows"])):
        return None
    return data


def _write(api, data, day=None):
    path = _path(api,day)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(data, f, allow_nan=False, ensure_ascii=False, separators=(",",":"))
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _link(url):
    try:
        parsed = urlsplit(url or "")
        return url if parsed.scheme in ("https","http") and parsed.hostname and not parsed.username else ""
    except (ValueError, TypeError):
        return ""


def _prepare(api, response, received, day):
    if not response.get("ok") or response.get("status") != "ready":
        return None
    stamp = received.astimezone(SH).isoformat()
    output = dict(ok=True,status="ready",source="youzi",source_api=api,src_chain=["youzi",api],
                  cached=True,as_of=stamp,fetched_at=stamp)
    if api == "trading_days":
        days = sorted({date.fromisoformat(d).isoformat() for d in response.get("days",[])})
        if not days:
            return None
        return dict(output,days=days,count=len(days),first=days[0],last=days[-1])
    rows = response.get("rows") or []
    if not rows:
        return None
    if api != "news":
        if api != "codes_" + response.get("ty",""):
            return None
        return dict(output,ty=response["ty"],rows=rows,count=len(rows))
    valid = []
    for row in rows:
        published = quote_time(row.get("show_time"))
        if (row.get("date") != day or not published or published.date().isoformat() != day
                or published > received or not row.get("title")):
            continue
        valid.append(dict(row,url=_link(row.get("url"))))
    if not valid:
        return None
    valid.sort(key=lambda x:quote_time(x["show_time"]), reverse=True)
    output["as_of"] = quote_time(valid[0]["show_time"]).isoformat()
    return dict(output,day=day,dates=[day],rows=valid,count=len(valid),total=len(valid))


async def news(day=None, limit=100):
    today = now().date()
    day = day or today.isoformat()
    data = await asyncio.to_thread(_read,"news",day)
    if not data:
        # A miss only records demand. One older day at most is handled per
        # scheduler run. Invalid/future dates can never reach the collector.
        if today-timedelta(days=365) <= date.fromisoformat(day) < today:
            _news_queue.setdefault(day,None)
            if len(_news_queue)>16:
                _news_queue.popitem(last=False)
        return _missing(day,"news",f"{day} 暂无已核验要闻",dates=[])
    rows = data["rows"][:limit] if limit else data["rows"]
    stale = day == today.isoformat() and now()-quote_time(data["fetched_at"]) > timedelta(minutes=20)
    return dict(data, rows=rows, count=len(rows), stale=stale)


async def code_names(ty):
    api = "codes_" + ty
    data = await asyncio.to_thread(_read,api)
    if not data:
        return _missing(None,api,"证券目录待采集",ty=ty)
    return dict(data,stale=now()-quote_time(data["fetched_at"]) > timedelta(days=1))


async def trading_days():
    data = await asyncio.to_thread(_read,"trading_days")
    if not data:
        return _missing(None,"trading_days","交易日历待采集",days=[])
    return dict(data,last_elapsed=max((d for d in data["days"] if d<=now().date().isoformat()),default=None),
                stale=now()-quote_time(data["fetched_at"]) > timedelta(days=1))


async def _collect_one(api, clock, day=None):
    existing = await asyncio.to_thread(_read, api, day)
    if existing:
        prior = quote_time(existing["fetched_at"])
        if api == "news":
            if day < clock.date().isoformat() or clock - prior < timedelta(minutes=9):
                return "cached"
        elif prior.date() == clock.date():
            return "cached"
    key = (api,day)
    if key in _last_attempt and clock-_last_attempt[key] < timedelta(minutes=5):
        return "cooldown"
    _last_attempt[key] = clock
    if api == "news":
        response = await mkt.news(day,limit=0)
    elif api == "trading_days":
        response = await mkt.trading_days(refresh=True)
    else:
        response = await mkt.code_names(api.removeprefix("codes_"),refresh=True)
    payload = _prepare(api,response,now(),day)
    if not payload:
        return "unverified"
    await asyncio.to_thread(_write, api, payload, day)
    return "ready"


async def collect(clock):
    """Single scheduler instance, serialized and independent of HTTP requests."""
    if not mkt.youzi.configured():
        return {"status":"disabled"}
    clock = clock.astimezone(SH)
    for key in list(_last_attempt):
        if clock-_last_attempt[key]>timedelta(days=1):
            _last_attempt.pop(key,None)
    tasks = [("news",clock.date().isoformat())]
    if _news_queue:
        previous,_ = _news_queue.popitem(last=False)
        tasks.append(("news",previous))
    tasks.extend([("trading_days",None), *(("codes_"+ty,None) for ty in mkt.CODE_NAME_TYPES)])
    results = {}
    for api,day in tasks:
        key = api + (":" + day if day else "")
        try:
            results[key] = await _collect_one(api,clock,day)
        except Exception as exc:
            results[key] = "error"
            log.warning("Youzi panel %s not refreshed (%s)",key,type(exc).__name__)
    log.info("Youzi local panel refresh %s",results)
    return results
