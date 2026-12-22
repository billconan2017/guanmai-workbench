"""Server-only local receipts. Never read candidate files on a historical replay.

The collector can prepare daily price bands. It cannot supply an order price,
mark, account change or signal. Consumers independently verify the current quote.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path

from app.services import disclosure_guard as guard, entry_limits, live_inputs
from app.services.data_evidence import SH
from app.services.exit_limits import _price, _same_code


def enabled():
    return os.getenv("GUANMAI_ENTRY_CHECKS") == "1"


def directory():
    return Path(os.getenv("GUANMAI_DISCLOSURE_PATH") or
                Path.home()/".local/share/guanmai/health/disclosure-watch/current.json").parent


def _read(path):
    try:
        row = json.loads(path.read_bytes())
        return row if isinstance(row,dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def issuer_issue(code, day, now, news, issuers):
    if guard.block_for(news, code):
        return "发行人公告风险"
    if (news.get("status") != "ready" or news.get("day") != day or news.get("stale")
            or news.get("retained") or now.date().isoformat() != day):
        return "本地公告未完成核验"
    published = guard._stamp(news.get("asof"))
    asof = guard._stamp(issuers.get("asof"))
    stamps = issuers.get("checked_at_by_code")
    stamp = guard._stamp(stamps.get(code)) if isinstance(stamps,dict) else None
    active, errors = issuers.get("active_codes"), issuers.get("errors_by_code")
    if not (issuers.get("day")==day and issuers.get("status") in ("ready","partial")
            and isinstance(active,list) and isinstance(errors,dict) and code not in errors
            and asof and stamp and published and stamp <= asof <= now
            and stamp.date() == now.date() and timedelta(0) <= now-stamp <= timedelta(minutes=10)
            and published <= now and now-published <= timedelta(minutes=5)):
        return "交易日公告待核验"
    if code in active:
        return "发行人公告风险"
    return ""


def verified_band(row, code, name, day, now):
    """Check the complete triplet and receipt clocks before reusing a daily band."""
    try:
        if not (entry_limits.MAIN.fullmatch(code) and row.get("status")=="ready"
                and row["code"] == code and row["name"] == name and row["day"] == day
                and now.date().isoformat()==day):
            return None
        proof, identity, quote, ths = (row[k] for k in ("proof","identity","quote","ths"))
        ins = row["instrument"]
        stamp, ir, qs, qr, req, rx, bt, tr = (guard._stamp(row.get(k)) for k in
            ("verified_at","instrument_received","requested_at","quote_received_at",
             "book_requested","book_received","disclosure_at","instrument_requested"))
        if not all(t and t.date()==now.date() for t in (stamp,ir,qs,qr,req,rx,bt,tr)):
            return None
        if not (tr <= ir <= min(qs,req) and qs <= qr <= stamp <= now
                and req <= rx <= stamp and bt <= stamp and stamp.strftime("%H:%M") < "11:30"
                and identity["name"] == ins["name"] == name and _same_code(ins,code)
                and ins.get("ei",entry_limits._symbol(code)[-2:])==entry_limits._symbol(code)[-2:]
                and float(ins["is"])==0 and float(ins["pk"])==.01
                and live_inputs.source_date(ins.get("od"))==identity["listing"]
                and proof["listing_date"]==identity["listing"] and proof["name"]==name
                and proof["observed_at"]==row["verified_at"]
                and proof["book_received_at"]==row["book_received"]
                and proof["requested_at"]==row["book_requested"]):
            return None
        batch, received = (guard._stamp(ths.get(k)) for k in ("batch_at","received_at"))
        if not (ths["source"]=="fuyao" and ths["status"]=="ready" and ths["day"]==day
                and ths["code"]==code and batch and received and batch.date()==now.date()
                and batch <= received <= stamp and received-batch<=timedelta(seconds=120)
                and entry_limits._open(batch) and ths["base"]==proof["base"]
                and ths["opening"]==proof["opening"]):
            return None
        original = entry_limits.crosscheck(code,day,identity,quote,[row["book"]],
                                           requested=req,received=rx,now=stamp)
        if (not original or any(proof.get(k)!=v for k,v in original[0].items()
                                if k!="fuyao_auction")
                or not entry_limits.usable(proof,code,day,stamp,quote)
                or guard._stamp(proof["quote_at"]) > qr):
            return None
        return proof
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def before_buy(code, name, day, now, news, issuers, *, quote=None, signal=None, ev=None):
    """Read the atomic head again. Stale/failed scans mean wait, never a clearance."""
    if (not guard._code(code) or guard._code(code)!=code or day!=now.date().isoformat()
            or not "09:30"<=now.strftime("%H:%M")<"11:30"):
        return None, "非当日买入核验窗口"
    issue = issuer_issue(code,day,now,news,issuers)
    if issue or guard.block_for(news,code,name):
        return None, issue or "证券风险警示"
    row = _read(directory()/"bands"/day/(code+".json"))
    proof = verified_band(row,code,name,day,now)
    if not proof:
        return None, "三方限价冲突" if row.get("status")=="conflict" else "三方买入限价待核验"
    if signal is not None:
        # The independent comparison has its own minute, fill and volume checks.
        stop = signal.get("limits") or {}
        if any(_price(stop.get(k))!=proof[k] for k in ("h","l","base")):
            return None, "观察信号与三方限价不符"
    elif not quote or not entry_limits.usable(proof,code,day,now,quote):
        return None, "当前报价与三方凭证不符或已过期"
    if ev and any(i["upper"] != proof["h"] for i in live_inputs.pool_limit_checks(code,ev,now)):
        return None, "当前股池与三方限价冲突"
    return proof, ""


def local_entry(code, day, now, quote):
    if guard._code(code)!=code or not code or now.date().isoformat()!=day:
        return []
    root = directory()
    row = _read(root/"bands"/day/(code+".json"))
    proof, _ = before_buy(code,row.get("name"),day,now,guard.screening(day,now),
                          _read(root/"issuer-status.json"),quote=quote)
    return [proof] if proof else []


def recheck(packets, candidates, day, now, news, ev):
    """Decorate prospective input packets only. Sell inputs remain unmodified."""
    if not enabled() or not "09:30" <= now.strftime("%H:%M") < "11:30":
        return
    issuers = _read(directory()/"issuer-status.json")
    for candidate in candidates:
        code = candidate["code"]
        packet = packets.get(code)
        if packet is None or not packet.get("quote"):
            continue
        proof, issue = before_buy(code,candidate.get("name"),day,now,news,issuers,
                                  quote=packet["quote"],ev=ev)
        if not issue:
            for item in packet.get("limits") or []:
                if str(item.get("t",""))[:10]!=day:
                    continue
                if item.get("exit_only") or item.get("execution_eligible") is False:
                    issue="当前限价仅供持仓退出，等待买入限价核验"
                    break
                if any(_price(item.get(k))!=proof[k] for k in ("h","l")):
                    issue="实时限价与三方凭证冲突"
                    break
        packet["entry_validation"] = {"issue":issue, "limits":[] if issue else [proof],
                "at":now.isoformat(), "issuer_at":issuers.get("asof")}


def status(code=None):
    now = datetime.now(SH)
    day = now.date().isoformat()
    root = directory()
    news = guard.screening(day, now)
    issuers = _read(root/"issuer-status.json")
    bands = _read(root/"bands"/day/".status.json")
    result = dict(day=day, checked_at=now.isoformat(), enabled=enabled(),
                  news=dict(status=news["status"],asof=news.get("asof"),count=news["count"]),
                  issuer={k:issuers.get(k) for k in ("day","asof","checked","requested","pending","status")},
                  bands={k:bands.get(k) for k in ("day","at","status","ready","pending","conflict","blocked",
                                                   "preopen_checked","preopen_aligned","error")})
    if code and guard._code(code)==code:
        alert = guard.block_for(news,code)
        row = _read(root/"bands"/day/(code+".json"))
        proof = verified_band(row,code,row.get("name"),day,now)
        result.update(code=code, risk=alert and alert["reason"],halt_day=alert and alert.get("halt_day"),
                      issuer_issue=issuer_issue(code,day,now,news,issuers),
                      issuer_at=(issuers.get("checked_at_by_code") or {}).get(code),
                      band_status=row.get("status","missing"),band_reason=row.get("reason"),
                      band_verified=bool(proof), verified_at=proof and proof["observed_at"])
    return result
