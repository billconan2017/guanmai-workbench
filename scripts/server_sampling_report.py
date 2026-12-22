"""Run both read-only sampling audits on one trading-day PostgreSQL snapshot."""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
HEALTH = Path.home() / '.local/share/guanmai/health'
SH = ZoneInfo('Asia/Shanghai')
SLOTS = ('10:02', '15:02')


async def session(day):
    from app.database import engine
    from app.services.market_session import session_state, stored_calendar
    try:
        dates = await asyncio.wait_for(stored_calendar(), timeout=8)
        return session_state(day, dates)['state']
    finally:
        await engine.dispose()


def audit(cutoff, directory, state):
    import psycopg2
    from app.config import get_settings
    from tools import check_live_sampling as check, diagnose_sampling_buckets as diagnosis

    sample = HEALTH / 'fixed-sample.json'
    codes = check.validate_sample(json.loads(sample.read_text(encoding='utf-8-sig')))
    cfg = get_settings()
    with closing(psycopg2.connect(
            host=cfg.pg_host, port=cfg.pg_port, user=cfg.pg_user, password=cfg.pg_password,
            dbname=cfg.pg_database, application_name='guanmai-sampling-report', connect_timeout=5,
            options='-c default_transaction_read_only=on -c statement_timeout=30000 -c lock_timeout=1500'
    )) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        report, rows = check.read_report(conn, codes, cutoff)
        baseline = check.save(directory, report, rows)
        detail, tables = diagnosis.read(conn, codes, cutoff)
    detail['verified_original_buckets'] = diagnosis.verify(detail, tables, baseline)
    diagnosis.add_meter(detail, tables, state / 'gateway_budget.sqlite3')
    path = diagnosis.save(directory, detail, tables)
    meter = detail['meter']['status']
    return dict(status='ready' if meter == 'observed' else 'partial', meter=meter,
                sampling=baseline.name, diagnosis=path.name, complete=report['complete'],
                verified_buckets=detail['verified_original_buckets'])


def save_status(directory, record):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile('w', dir=directory, delete=False, encoding='utf-8') as tmp:
        json.dump(record, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, directory / 'status.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--until', choices=SLOTS, help='Shanghai cutoff (default: latest due slot today)')
    args = parser.parse_args()
    os.umask(0o077)
    now = datetime.now(SH)
    day = now.date().isoformat()
    slot = args.until or max((s for s in SLOTS if s <= now.strftime('%H:%M')), default=None)
    if now.weekday() >= 5 or not slot or slot > now.strftime('%H:%M'):
        print(day, 'skipped: weekend or cutoff not reached')
        return 0
    directory = HEALTH / 'sampling-report' / day / slot.replace(':', '')
    cutoff = datetime.fromisoformat(f'{day}T{slot}:00').replace(tzinfo=SH)
    record = dict(as_of=cutoff.isoformat(), started_at=now.isoformat())
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(os.environ.get('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))
        state = Path(os.environ.get('GUANMAI_STATE', Path.home()/'.local/share/guanmai/postgres'))
        if 'GUANMAI_STATE' in os.environ:
            os.environ.setdefault('PG_HOST', str(state / 'socket'))
        sys.path[:0] = [str(ROOT), str(ROOT/'backend')]
        trading = asyncio.run(session(day))
        if trading == 'closed':
            print(day, 'skipped: exchange closed')
            return 0
        if trading != 'open':
            record.update(status='skipped', reason='calendar_unknown')
        else:
            save_status(directory, dict(record, status='running'))
            record.update(audit(cutoff, directory, state))
    except Exception as exc:
        # Never log a connection string, database exception body or sample.
        record.update(status='error', reason=type(exc).__name__)
    record['finished_at'] = datetime.now(SH).isoformat()
    save_status(directory, record)
    print(json.dumps(record, ensure_ascii=False))
    return 1 if record['status'] == 'error' else 0


if __name__ == '__main__':
    raise SystemExit(main())
