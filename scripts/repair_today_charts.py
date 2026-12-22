"""Post-close continuation of the dated all-market minute campaign.

A timer fires this after close. When the day has no campaign yet (nobody
launched one manually), the first post-close fire creates the full-market
scope itself, so every trading day is covered without a human. An existing
same-day scope with receipts only resumes (--resume-archive), and the
Beijing 5m adapter follows with its own lock. The campaign's own job.lock
makes a second concurrent run exit without touching anything. Each pass is
one sweep; the timer's later fires continue interrupted work. No PostgreSQL
writes, no trading code.
"""
import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'backend'), str(ROOT)]
if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.environ.get('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))
    state = Path(os.environ.get('GUANMAI_STATE', Path.home()/'.local/share/guanmai/postgres'))
    os.environ.setdefault('PG_HOST', str(state/'socket'))
    os.environ.setdefault('PG_PORT', '55440')
    os.environ.setdefault('PG_DATABASE', 'postgres')

from app.database import engine
from app.services.data_evidence import SH
from app.services.market_session import session_state, stored_calendar

HEALTH = Path.home()/'.local/share/guanmai/health/chart-repair'


def campaign_dir(day):
    from app.chart_feed.store import ParquetStore
    return ParquetStore().root/'_today_repair'/day


def resumable(day, now, calendar):
    """Only a confirmed trading day after 15:35 with an original campaign."""
    if session_state(day, calendar)['state'] != 'open':
        return False
    if now.date().isoformat() != day or now.strftime('%H:%M') < '15:35':
        return False
    output = campaign_dir(day)
    return (output/'job.lock').is_file() and (output/'scope.json').is_file()


def startable(day, now, calendar):
    """A confirmed trading day after close with no campaign yet: create one.

    The 15:35 floor leaves the close-minutes and archive jobs their window;
    a manually launched intraday campaign already owns job.lock and is
    resumed instead. Unknown weekdays fail closed through session_state.
    """
    if session_state(day, calendar)['state'] != 'open':
        return False
    if now.date().isoformat() != day or now.strftime('%H:%M') < '15:35':
        return False
    output = campaign_dir(day)
    return not (output/'job.lock').is_file()


def run_child(script, *args):
    """One campaign pass per fire. A held job.lock exits fast, never queues."""
    # A full-market archive sweep at 100 rpm needs ~2h for 5200 symbols plus
    # retries; 3h used to kill the pass mid-sweep. 8h covers a whole night.
    proc = subprocess.run([sys.executable, str(ROOT/'scripts'/script), *args],
                          capture_output=True, text=True, timeout=8*3600)
    tail = (proc.stdout or '').strip().splitlines()
    return dict(script=script, returncode=proc.returncode,
                last=tail[-1][:400] if tail else None,
                error=(proc.stderr or '').strip()[:200] or None)


async def main(day=None):
    now = datetime.now(SH)
    calendar = sorted(set(await stored_calendar()))
    day = day or now.date().isoformat()
    results = []
    if resumable(day, now, calendar):
        results.append(run_child('backfill_today_charts.py', '--day', day,
                                 '--resume-archive', '--workers', '4', '--rpm', '100'))
        # The BJ adapter reads the same scope; its own lock and rate apply.
        results.append(run_child('backfill_bj_chart_day.py', '--day', day))
        status = 'ran'
    elif startable(day, now, calendar):
        # No campaign today: create the full-market scope after close. The
        # child's cli() takes the fresh-scope branch when job.lock is absent
        # even with --resume-archive, and run() then does a single archive
        # sweep (the non-archive loop would wait for future minutes forever).
        # goal()/scope() re-verify the trading day and dated roster; after
        # 15:35 archive_pause yields to any live session, so 4 workers and
        # the 100 rpm archive ceiling are safe.
        results.append(run_child('backfill_today_charts.py', '--day', day,
                                 '--resume-archive', '--workers', '4', '--rpm', '100'))
        results.append(run_child('backfill_bj_chart_day.py', '--day', day))
        status = 'started'
    else:
        status = 'skipped'
    body = dict(day=day, at=now.isoformat(), status=status, results=results)
    HEALTH.mkdir(parents=True, exist_ok=True)
    tmp = (HEALTH/(day+'.json')).with_suffix('.tmp')
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2))
    tmp.replace(HEALTH/(day+'.json'))
    print(json.dumps(body, ensure_ascii=False), flush=True)
    # A failed pass is reported, not fatal: the next timer fire retries and
    # the campaign checkpoint keeps every accepted minute.
    return body


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day')
    args = parser.parse_args()
    async def run():
        try:
            await main(args.day)
        finally:
            await engine.dispose()
    asyncio.run(run())