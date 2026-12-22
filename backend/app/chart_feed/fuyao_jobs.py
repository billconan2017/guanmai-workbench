"""Read-only references. Schedules use the server's Shanghai trading calendar.

One batch for the frozen auction candidates; the historical benchmark is a
different population. Missed data can be retried once, never on page loads.
"""
import asyncio
from datetime import datetime
import json
import logging

from app.adapters import fuyao
from app.services import fuyao_daily, fuyao_panels
from app.services.market_session import session_state

log = logging.getLogger(__name__)
# Re-visiting a ready day is strictly local; all collectors share one cooldown.
SCHEDULE = {
    'auction': ((9, 26), (9, 29)),
    'benchmark': ((9, 28), (15, 38)),
    'limit_up': ((15, 35), (16, 5)),
    'daily': ((18, 45), (21, 0)),
}


def register(owner):
    for kind, times in SCHEDULE.items():
        for hour, minute in times:
            owner.scheduler.add_job(
                run, 'cron', args=(owner, kind), id=f'fuyao-{kind}-{hour:02}{minute:02}',
                timezone=fuyao.SH, day_of_week='mon-fri', hour=hour, minute=minute,
                second=5, coalesce=True, max_instances=1, misfire_grace_time=60)


async def run(owner, kind):
    now = owner.clock().astimezone(fuyao.SH)
    day = now.date().isoformat()
    if now.weekday() >= 5 or not owner._elect():
        return
    record = dict(kind=kind, day=day, started_at=now.isoformat())
    try:
        session = session_state(day, await owner._calendar())
        if session['state'] == 'closed':
            return
        if not session['is_trade_day']:
            raise fuyao.ReferenceUnavailable('calendar_unknown')
        if kind == 'daily':
            result = await asyncio.to_thread(fuyao_daily.refresh, day)
            record.update(status=result['status'], through=result['last_day'], rows=result['rows'])
        else:
            data = await fuyao_panels.collect(kind, day)
            record.update({k: data.get(k) for k in
                           ('status','count','reason','requests','received_at','provider_at','source_at')})
    except fuyao.ReferenceUnavailable as exc:
        safe = {'calendar_unknown','rate_limited','daily_limited','quota cooldown'}
        record.update(status='failed', reason=str(exc) if str(exc) in safe else 'reference_unavailable')
    except Exception as exc:
        # Never log a provider body, header or pre-signed download link.
        record.update(status='failed', reason=type(exc).__name__)
    record['finished_at'] = datetime.now(fuyao.SH).isoformat()
    if record['status'] not in ('ready','partial'):
        log.warning("同花顺采集 %s %s %s", kind, day, record.get('reason'))
    folder = fuyao._quota_dir()/'jobs'/day
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fuyao._record(folder/f"{kind}-{now:%H%M%S}.json", record)
    return record


def status(day):
    root = fuyao._quota_dir()
    try:
        quota = json.loads((root/'quota.json').read_text())
    except (OSError, ValueError):
        quota = {}
    runs = []
    for f in sorted((root/'jobs'/day).glob('*.json')):
        try:
            runs.append(json.loads(f.read_text()))
        except (OSError,ValueError):
            continue
    from app.chart_feed import collector
    instance = collector._instance
    scheduler = instance.scheduler if instance is not None else None
    active_jobs = {j.id: j.next_run_time.isoformat() for j in scheduler.get_jobs()
                   if j.id.startswith('fuyao-') and j.next_run_time} if scheduler and scheduler.running else {}
    daily = fuyao_daily.status()
    return {
        'day':day, 'src_chain':['fuyao'], 'as_of':daily.get('as_of'),
        'daily':{k:daily.get(k) for k in ('status','first_day','last_day','rows','codes','days','gaps')},
        'meter':{k:quota.get(k) for k in ('day','calls','throttled','daily_limited','next_at')},
        'runs':runs, 'next_runs':active_jobs,
        'panels':{kind:{k:v for k,v in fuyao_panels.read(kind,day).items() if k in
                        ('status','reason','count','received_at','provider_at','source_at')}
                  for kind in fuyao_panels.PATHS},
        'times_shanghai':{k:[f'{h:02}:{m:02}:05' for h,m in times] for k,times in SCHEDULE.items()},
    }
