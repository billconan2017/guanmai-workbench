"""Minute funding for positions, recent exits and today's signals. No trading writes.

The CLI may bridge a deployment until the next service reload. The two entry
points share a nonblocking host lock and a persisted per-minute reservation.
"""
import argparse
import asyncio
from datetime import datetime, timedelta
import fcntl
import json
import logging
import os
from pathlib import Path

if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.getenv('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))
    if os.getenv('GUANMAI_STATE'):
        os.environ.setdefault('PG_HOST', str(Path(os.environ['GUANMAI_STATE'])/'socket'))

from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH, quote_time
from app.services.derive import _write_json
from app.services.market_session import session_state, stored_calendar
from app.shadow import store as shadow_store
from app.youzi import service

LOG = logging.getLogger(__name__)
BATCH = 20
LIMIT = 2 * BATCH  # Two serial POSTs per minute, including any recovery.
DENIED = {'not_configured', 'expired', 'invalid_key', 'access_denied', 'http_429'}
TRANSIENT = {'timeout', 'transport_error', 'bad_payload', 'http_500', 'http_502', 'http_503', 'http_504'}


def in_session(at):
    hm = at.strftime('%H:%M')
    return at.weekday() < 5 and ('09:31' <= hm <= '11:30' or '13:01' <= hm <= '15:00')


async def _candidates(day, sessions):
    async with engine.connect() as conn:
        # A position can outlive its signal date. Project only stock codes,
        # without starting a ledger, running a mark or locking any account.
        held = (await conn.execute(text("""SELECT DISTINCT p->>'code' AS code
            FROM wb_sim_account, LATERAL jsonb_array_elements(state->'positions') p
            WHERE id=1 AND coalesce(p->>'closed_at','')=''
              AND CASE WHEN (p->>'shares') ~ '^[0-9]+([.][0-9]+)?$'
                       THEN (p->>'shares')::numeric > 0 ELSE false END
            ORDER BY code"""))).scalars().all()
        signals = (await conn.execute(text("""SELECT DISTINCT code FROM wb_paper_signals
            WHERE trade_date=:d ORDER BY code"""), {'d': day})).scalars().all()
        # Keep sale-day observations and the next two exchange sessions:
        # a next-day research entry first becomes sellable one session later.
        sold = (await conn.execute(text("""SELECT o->>'code' AS code
            FROM wb_sim_account, LATERAL jsonb_array_elements(state->'orders') o
            WHERE id=1 AND o->>'side'='sell'
              AND left(o->>'at',10)=ANY(CAST(:days AS text[]))
            GROUP BY 1 ORDER BY max(o->>'at') DESC, 1"""),
            {'days': sessions})).scalars().all()
    return held, signals, sold


def _shadow_codes(sessions):
    # The existing reader uses SQLite mode=ro. No account is created on a
    # host without a research ledger. Only codes leave this worker.
    _, docs = shadow_store.load()
    ledger = docs.get('ledger') or {}
    books = (ledger, ledger.get('observer') or {})
    held = [p.get('code') for book in books
            for p in book.get('positions') or []
            if not p.get('closed_at') and (p.get('shares') or 0) > 0]
    sold = [o.get('code') for book in books for o in reversed(book.get('orders') or [])
            if o.get('side') == 'sell' and str(o.get('at'))[:10] in sessions]
    return held, sold


async def _batch(codes):
    try:
        async with asyncio.timeout(22):
            return await service.fund_1min(codes, scheduled=True)
    except TimeoutError:
        return {'ok': False, 'code': 'timeout'}


def _roster(held, signals):
    def valid(c):
        return isinstance(c, str) and len(c) == 6 and c.isascii() and c.isdigit()

    # Reserve at least one rotating slot even if an oversized position list
    # arrives. Ordinary one-name books always fit at the head of batch one.
    priority = list(dict.fromkeys(c for c in held if valid(c)))[:LIMIT-1]
    pinned = set(priority)
    rotation = list(dict.fromkeys(c for c in [*held, *signals] if valid(c) and c not in pinned))
    return priority, rotation


def _now():
    return datetime.now(SH)


def latest_report(day, now):
    """Show the last sweep's counts separately from full-market coverage."""
    path = service._health_dir(create=False)/'youzi-fund-minute.json'
    try:
        report = json.loads(path.read_text())
    except (ValueError, OSError):
        return None
    if not isinstance(report, dict) or report.get('day') != day:
        return None
    if report.get('status')=='running' and report.get('previous'):
        report = {**report['previous'], 'refreshing':True, 'attempt_slot':report['slot']}
    stamp = quote_time(report.get('oldest_source_at'))
    age = int((now-stamp).total_seconds()) if stamp else None
    return {**report, 'source': service.FUND_1MIN_ARCHIVE_API, 'age_seconds': age,
            'stale': age is None or not 0 <= age <= 120 or not report.get('archived')
                     or bool(report.get('errors'))
                     or report.get('fresh',0)<report.get('pool',0)}


async def collect(at, calendar=stored_calendar):
    day = at.date().isoformat()
    if not in_session(at):
        return {'status': 'closed'}
    days = await calendar()
    if session_state(day, days)['state'] != 'open':
        return {'status': 'closed'}
    sessions = sorted({d for d in days if d <= day and datetime.fromisoformat(d).weekday()<5})[-3:]
    root = service._health_dir()
    path = root/'youzi-fund-minute.json'
    slot = at.strftime('%Y-%m-%d %H:%M')
    with (root/'youzi-fund-minute.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy'}
        last = json.loads(path.read_text()) if path.exists() else {}
        if last.get('slot', '') >= slot:
            return {'status': 'claimed'}
        if last.get('retry_at', 0) > at.timestamp():
            return {'status': 'cooldown'}
        held, signals, sold = await _candidates(day, sessions)
        errors = []
        try:
            shadow, shadow_sold = await asyncio.to_thread(_shadow_codes, sessions)
        except Exception as exc:
            # Do not lose the primary book on an unavailable shadow checkout.
            shadow, shadow_sold = [], []
            errors.append('shadow_'+type(exc).__name__)
        priority, rotation = _roster([*held, *shadow, *sold, *shadow_sold], signals)
        roster = set(priority + rotation)
        held_codes = roster.intersection(held + shadow)
        exit_codes = roster.intersection(sold + shadow_sold)
        total = len(priority) + len(rotation)
        start = (last.get('cursor', 0) % len(rotation)) if rotation and last.get('day') == day else 0
        selected = (priority + rotation[start:] + rotation[:start])[:LIMIT]
        report = dict(day=day, slot=slot, status='running', pool=total, requested=0,
                      held=len(held_codes), recent_exits=len(exit_codes), sessions=sessions,
                      priority=len(priority), cursor=start, batches=0, errors=errors, archived=False)
        previous = last.get('previous',last) if last.get('day')==day else {}
        _write_json(path, {**report,'previous':previous if previous.get('archived') else None})
        series = {}
        pending = {}
        report['recoveries'] = []
        for index in range(0, len(selected), BATCH):
            if _now().strftime('%Y-%m-%d %H:%M') != slot:
                report['errors'].append('slot_ended')
                break
            codes = selected[index:index+BATCH]
            report['batches'] += 1
            report['requested'] += len(codes)
            if rotation:
                # Pinned names must never advance the fair rotation cursor.
                report['cursor'] = (start+max(0,report['requested']-len(priority))) % len(rotation)
            try:
                body = await _batch(codes)
                # Use a spare slot only for transient failures. Never displace
                # another batch, cross a minute, or retry a quota refusal.
                now = _now()
                if (body.get('code') in TRANSIENT and len(selected) <= BATCH
                        and now.strftime('%Y-%m-%d %H:%M') == slot and now.second <= 35):
                    report['recoveries'].append(body['code'])
                    report['batches'] += 1
                    body = await _batch(codes)
                if body.get('code') in DENIED:
                    report['errors'].append(body['code'])
                    report['retry_at'] = _now().timestamp() + (60 if body['code']=='http_429' else 300)
                    break
                if not body.get('ok') or body.get('source_date') != day:
                    code = body.get('code')
                    report['errors'].append(code if code in TRANSIENT else 'no_current_data')
                    continue
                series.update(body['series'])
                pending.update(body['series'])
                # Do not let a slow second batch make a position's timely
                # receipt unavailable to an intervening decision.
                if index == 0 and priority and len(selected) > BATCH and set(priority).intersection(pending):
                    await service._write_fund_1min_archive(day, dict(pending))
                    pending.clear()
                    report['archived'] = True
            except Exception as exc:
                report['errors'].append(type(exc).__name__)
        if pending:
            try:
                await service._write_fund_1min_archive(day, pending)
                report['archived'] = True
            except Exception as exc:
                report['archived'] = False
                report['errors'].append('archive_'+type(exc).__name__)
        end = _now()
        window = service.funding_window(series, selected, end)
        fresh = len(window['fresh_codes'])
        report.update(held_fresh=len(held_codes.intersection(window['fresh_codes'])),
                      recent_exits_fresh=len(exit_codes.intersection(window['fresh_codes'])))
        report['priority_fresh'] = len(set(priority).intersection(window['fresh_codes']))
        report.update(received=len(series), fresh=fresh, oldest_source_at=window['as_of'],
                      finished_at=end.isoformat(), status='empty_pool' if not total and not errors else
                      'failed' if not report['archived'] else
                      'ready' if fresh == total and not errors else 'partial')
        _write_json(path, report)
        # Unlike the merged day archive, this describes only this sweep. Never
        # put orders, account identifiers or credentials in diagnostics.
        try:
            path_log = root / f'youzi-fund-minute-{day}.jsonl'
            # The web service and bridge can have different umasks.
            with open(path_log, 'a', encoding='utf-8',
                      opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600)) as out:
                out.write(json.dumps({**report, 'attempted': selected[:report['requested']],
                                      'source_times': window['source_times']}) + '\n')
        except OSError as exc:
            LOG.warning('Funding sweep diagnostics unavailable (%s)', type(exc).__name__)
        LOG.log(logging.INFO if report['status']=='ready' else logging.WARNING, 'youzi funding %s', report)
        return report


async def _relay(once, until_reload=False):
    today = _now().date()
    try:
        while (at := _now()).date() == today or until_reload:
            if not once and (at.weekday()>=5 or at.strftime('%H:%M')>'15:00'):
                if not until_reload:
                    break
                tomorrow = (at+timedelta(days=1)).replace(hour=9, minute=30, second=5, microsecond=0)
                await asyncio.sleep((tomorrow-at).total_seconds())
                continue
            try:
                result = await collect(at)
            except Exception as exc:
                result = {'status':'error', 'reason':type(exc).__name__}
            if once or result['status']!='closed':
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if once:
                return
            # The bridge gets the same reservation first. The 08-second
            # in-process job stays available if the bridge is absent.
            due = at.replace(second=5, microsecond=0) + timedelta(minutes=1)
            await asyncio.sleep(max(0, (due-_now()).total_seconds()))
    finally:
        await service.youzi.close()
        await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--once', action='store_true')
    modes.add_argument('--until-reload', action='store_true',
                       help='Use only in a transient unit bound to the running web service')
    args = parser.parse_args()
    asyncio.run(_relay(args.once, args.until_reload))
