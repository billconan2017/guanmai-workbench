"""Publish display-only THS memberships from local, dated evidence.

The existing 08:30 taxonomy unit can fill legacy gaps through one bounded
official reverse lookup. No requests on holidays, off-line replay or web reads.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import sys

import psycopg2

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))
from app.adapters import fuyao
from app.services import classify as service, ths_taxonomy
from app.services.data_evidence import SH


def read_local(date=None):
    """Use only the workbench socket, never the legacy fallback DSN."""
    state = Path(os.environ["GUANMAI_STATE"])
    with closing(psycopg2.connect(host=str(state / "socket"), port=int(os.environ["PG_PORT"]),
                                  user=os.environ["PG_USER"], dbname=os.environ["PG_DATABASE"],
                                  connect_timeout=6, options="-c statement_timeout=6000")) as db:
        db.set_session(readonly=True, autocommit=True)
        with db.cursor() as cur:
            now = datetime.now(SH)
            if date is None:
                cur.execute("""SELECT max(trade_date) FROM wb_evidence
                    WHERE api='basic_stock_list' AND status IN ('ready','local')
                    AND trade_date<=%s""", (now.date().isoformat(),))
                date = cur.fetchone()[0]
                if not date:
                    raise RuntimeError("no dated stock list")
            day = service._day(date)
            cur.execute("""SELECT api,status,payload,fetched_at FROM wb_evidence
                           WHERE trade_date=%s AND api=ANY(%s)""", (day, list(service.SOURCES)))
            ev = {api:dict(status=status, payload=payload, fetched_at=stamp, trade_date=day)
                  for api, status, payload, stamp in cur}
            cur.execute("""SELECT payload FROM wb_evidence
                           WHERE api IN ('basic_trade_calendar','calendar_next_year')
                           AND status IN ('ready','local') AND trade_date<=%s
                           ORDER BY fetched_at DESC LIMIT 6""", (now.date().isoformat(),))
            calendar = {str(d).replace("-", "") for (dates,) in cur if isinstance(dates, list)
                        for d in dates}
    return day, ev, now.weekday() < 5 and now.strftime("%Y%m%d") in calendar


def sync_reference(codes, now, *, allow_fetch=False, receipt=None):
    """Supplement missing memberships outside the frozen strategy reference file."""
    extra = service.overrides()
    prior = extra.get("stocks", {})
    needed = sorted(c for c in codes if c not in prior or prior[c].get("src") == fuyao.SOURCE)
    if not needed:
        return {"calls": 0, "status": "covered"}
    if receipt is not None:
        packet = receipt
    elif not allow_fetch or extra.get("checked_at", "")[:10] == now.date().isoformat():
        return {"calls": 0, "status": "local"}
    elif len(needed) > fuyao.MAX_BATCH:
        # A missing/corrupt legacy snapshot must not fan out full-market requests.
        return {"calls": 0, "status": "unexpected_gap_count", "missing": len(needed)}
    else:
        packet = fuyao.lookup(needed)
    returned, missing = packet["stocks"], packet["gaps"]
    if (set(returned) | set(missing) != set(needed) or set(returned) & set(missing)
            or not returned):
        raise ValueError("invalid or empty reverse lookup")
    for entry in returned.values():
        if (entry.get("src") != fuyao.SOURCE or entry.get("evidence") != fuyao.PATH
                or not service._name(entry.get("board"))
                or not service._time(entry.get("fetched_at"))
                or not str(entry.get("board_code", "")).startswith("881")):
            raise ValueError("invalid reverse lookup entry")
    # Keep human-curated notes and unrelated references. Withdraw explicitly
    # empty/ambiguous automatic matches. Missing response rows are not removals.
    kept = {k:v for k,v in prior.items() if k not in missing or
            missing[k] not in {"no_881","ambiguous_881"}}
    latest = {**extra, "checked_at": now.isoformat(), "stocks": {**kept, **returned},
              "gaps": missing, "receipts": packet["receipts"]}
    service._write(service.root() / "classify_overrides.json", latest)
    return dict(calls=0 if receipt else packet["calls"], matched=len(returned),
                missed=len(missing), status="replay" if receipt else "updated")


def refresh(day=None, *, use_official=False, report_dir=None, receipt=None):
    day, ev, is_open = read_local(day)
    now = datetime.now(SH)
    local = ths_taxonomy.load()
    base, auction = service.universe(day, ev)
    gaps = {c for c in base.keys() | auction.keys() if not local["stocks"].get(c, {}).get("industry")}
    directory = service.root()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "classify_overrides.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            checks = sync_reference(gaps, now, allow_fetch=use_official and is_open, receipt=receipt)
        except fuyao.ReferenceUnavailable as exc:
            checks = dict(status="unavailable", reason=str(exc))
    report_dir = report_dir or REPO / "data/research"
    result = service.publish_day(day, ev)
    # The prior day's 16:20 catalogs may arrive after the 15:45 freeze.
    # Refresh the independent crosscheck report, never the frozen classifications.
    service._write(Path(report_dir) / f"classify_check_{day}.json", service.crosscheck(day, ev, local))
    return dict(day=day, catalog=checks, counts=result["counts"], universe=result["universe"],
                unclassified=result["unclassified"], as_of=result["as_of"])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--day")
    ap.add_argument("--report-dir", type=Path)
    policy = ap.add_mutually_exclusive_group()
    policy.add_argument("--refresh", action="store_true")
    policy.add_argument("--receipt", type=Path)
    args = ap.parse_args()
    receipt = json.loads(args.receipt.read_text()) if args.receipt else None
    print(json.dumps(refresh(args.day, use_official=args.refresh, report_dir=args.report_dir,
                             receipt=receipt), ensure_ascii=False))


if __name__ == "__main__":
    main()
