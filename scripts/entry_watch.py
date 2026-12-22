"""Server-side scheduler for data receipts. Never runs a strategy or opens an order."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / "backend")]
from app.liangmai.parsing import records, source_date
from app.services import market_session
from app.services.data_evidence import SH
from scripts import disclosure_watch

ROOT = disclosure_watch.HISTORY.parent


def clock():
    return datetime.now(SH)


def due(job, now):
    t = now.strftime("%H:%M")
    if job == "bands":
        return "08:50" <= t < "11:30"
    return "08:20" <= t <= "15:10" or "16:00" <= t < "16:15" or "18:00" <= t < "21:30"


def calendar(cur, now):
    cur.execute("""SELECT payload FROM wb_evidence
        WHERE api IN ('basic_trade_calendar','calendar_previous_year','calendar_next_year')
        AND status IN ('ready','local') AND fetched_at<=%s
        ORDER BY fetched_at DESC LIMIT 24""", (now,))
    seen = {}
    for data, in cur.fetchall():
        if isinstance(data, list):
            dates = {d for x in data if (d:=source_date(x))}
            for year in {d[:4] for d in dates}:
                seen.setdefault(year, {d for d in dates if d[:4] == year})
    return sorted(set().union(*seen.values()))


def roster(cur, now, sessions, job):
    """Priority order only affects fetch scheduling. No rankings or signals are written."""
    day = now.date().isoformat()
    prev = max((d for d in sessions if d < day), default=None)
    cur.execute("""SELECT payload FROM wb_evidence WHERE api='basic_stock_list'
        AND trade_date<=%s AND fetched_at<=%s AND status='ready'
        ORDER BY trade_date DESC,fetched_at DESC LIMIT 1""", (day,now))
    names = {}
    for r in records((cur.fetchone() or ([],))[0]):
        c = str(r.get("dm") or r.get("code") or "").split(".")[0]
        name = r.get("mc") or r.get("name")
        if c not in names or names[c] != name:
            names[c] = name if c not in names else None
    ordered, unknown = {}, set()
    def add(code, fallback=None):
        if not isinstance(code, str) or not re.fullmatch(r"[036489]\d{5}", code):
            return
        name = names.get(code, fallback)
        if not isinstance(name,str) or not name.strip():
            unknown.add(code)
            return
        ordered.setdefault(code, name)
    cur.execute("""SELECT code, name FROM wb_paper_signals WHERE trade_date=%s AND created_at<=%s
        ORDER BY CASE strategy WHEN 'close_auction_v2' THEN 0
            WHEN 'morning_dynamic_v2' THEN 1 ELSE 2 END, id""", (day,now))
    for row in cur.fetchall():
        add(*row)
    cur.execute("""SELECT code, name FROM wb_model_candidates WHERE trade_date=%s AND observed_at<=%s
        UNION SELECT code, name FROM wb_plans WHERE trade_date=%s AND created_at<=%s ORDER BY code""",
                (day,now,day,now))
    for row in cur.fetchall():
        add(*row)
    cur.execute("""SELECT payload FROM wb_paper_batches WHERE phase='review'
        AND trade_date=%s AND created_at<=%s""",(prev,now))
    frozen = (cur.fetchone() or ({},))[0]
    if frozen.get("window",{}).get("buy_date") != day:
        frozen = {}
    for group in (frozen, frozen.get("context_strategy"), frozen.get("observation")):
        for r in (group or {}).get("rows") or []:
            add(r.get("code"),r.get("name"))
    cur.execute("SELECT codes FROM wb_auction_poll_days WHERE trade_date=%s AND started_at<=%s",(day,now))
    for c in (cur.fetchone() or ([],))[0]:
        add(c)
    cur.execute("""SELECT DISTINCT code FROM wb_selection_observations
        WHERE trade_date=%s AND observed_at<=%s ORDER BY code""",(day,now))
    for c, in cur.fetchall():
        add(c)
    from app.shadow import store
    feed = store.load_screen(day).get("feed") or {}
    if feed.get("day") == day:
        for name in ("roster","leaders_candidates"):
            for c in feed.get(name) or {}:
                add(c)
    # Before poll freeze cover all potential replacements. Later, scan the
    # frozen set and fresh discoveries, without polling the whole market.
    if job == "issuer" and now.strftime("%H:%M") < "09:30":
        cur.execute("SELECT DISTINCT code FROM wb_paper_signals WHERE trade_date=%s AND created_at<=%s",
                    (prev,now))
        for c, in cur.fetchall():
            add(c)
        for c in frozen.get("hot_codes") or []:
            add(c)
    return ordered, dict(previous_day=prev, review_ready=bool(frozen),
                         missing_names=sorted(unknown-ordered.keys()))


def prepare(job, now):
    from scripts.youzi_ab import local_db
    day = now.date().isoformat()
    with closing(local_db()) as db, db.cursor() as cur:
        sessions = calendar(cur,now)
        state = market_session.session_state(day,sessions)["state"]
        if state != "open":
            return {}, dict(session=state)
        codes, info = roster(cur,now,sessions,job)
    return codes, dict(session=state,**info)


def run(job, now, root=ROOT, *, preview=False):
    day = now.date().isoformat()
    report = dict(job=job,day=day,started_at=now.isoformat())
    if not preview and not due(job,now):
        return dict(report,status="outside_window")
    codes, info = prepare(job,now)
    report.update(info, requested=len(codes))
    if info["session"] != "open":
        return dict(report,status="closed" if info["session"]=="closed" else "calendar_unknown")
    if preview or not codes:
        return dict(report,status="preview" if codes else "missing_roster")
    at = clock()
    if at.date()!=now.date() or not due(job,at):
        return dict(report,status="outside_window")
    if job=="issuer":
        from scripts import issuer_watch
        result = issuer_watch.refresh(codes,at,root)
        # Publish after the complete scan. The local news timer runs independently.
        disclosure_watch.publish(clock())
    else:
        from scripts import entry_band_watch
        result = entry_band_watch.refresh(codes,at,root)
    for k in ("status","checked","pending","new_ids","requests","verified","ready","conflict","blocked",
              "preopen_checked","preopen_aligned","reason","error","instruments","snapshots"):
        x = result.get(k)
        if isinstance(x,list):
            report[k]=len(x)
        elif isinstance(x,int) or (k in ("status","reason","error") and isinstance(x,str)):
            report[k]=x
    report.setdefault("status","unknown")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", choices=["bands","issuer"])
    parser.add_argument("--preview",action="store_true",help="Only count local candidates")
    args=parser.parse_args()
    os.umask(0o077)
    now=clock()
    if args.preview:
        print(json.dumps(run(args.job,now,preview=True),ensure_ascii=False))
        return 0
    ROOT.mkdir(parents=True,mode=0o700,exist_ok=True)
    with (ROOT/(args.job+".run.lock")).open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("already_active",args.job)
            return 0
        try:
            report=run(args.job,now)
        except Exception as exc:
            report=dict(job=args.job,day=now.date().isoformat(),started_at=now.isoformat(),
                        status="failed",error=type(exc).__name__)
        report["finished_at"]=clock().isoformat()
        disclosure_watch._replace(ROOT/(args.job+"-job.json"),report)
        if report["status"] not in ("closed","outside_window"):
            archive=ROOT/"runs"/report["day"]
            archive.mkdir(parents=True,exist_ok=True)
            with (archive/(args.job+".jsonl")).open("a",encoding="utf-8") as fh:
                print(json.dumps(report,ensure_ascii=False),file=fh,flush=True)
        print(json.dumps(report,ensure_ascii=False))
        return int(report["status"] in ("calendar_unknown","missing_roster","failed","unknown"))


if __name__ == "__main__":
    sys.exit(main())
