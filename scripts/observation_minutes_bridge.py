"""Temporary display-only XMIN coverage until the active 8899 process exits.

The permanent collector uses one combined sweep. This bridge only visits
codes outside the older sweep and never writes to PostgreSQL.
"""
import argparse
import asyncio
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(Path(os.getenv('GUANMAI_CONFIG', Path.home()/'.config/guanmai/runtime.env')))

from app.chart_feed import youzi_minutes as yz
from app.chart_feed.sina_minutes import pool_codes
from app.services.market_session import session_state, stored_calendar
from app.services.data_evidence import SH
from app.services.derive import _write_json
from app.youzi.market import youzi


def session(at):
    hm = at.strftime('%H:%M')
    return at.weekday()<5 and ('09:31'<=hm<='11:30' or '13:01'<=hm<='15:00')


async def run_once(now, path):
    day = now.date().isoformat()
    if not session(now) or session_state(day,await stored_calendar())['state']!='open':
        return {'status':'closed'}
    prior = json.loads(path.read_text()) if path.exists() else {}
    if prior.get('at') and (now-datetime.fromisoformat(prior['at'])).total_seconds()<60:
        return {'status':'cooldown'}
    core = set(await pool_codes(day,now))
    extra = await yz.observation_extras(day,core)
    remaining = max(0,yz.MAX_CODES_PER_FILL-len(core))
    if extra:
        start = int(now.timestamp()/60)*remaining % len(extra)
        extra = (extra[start:]+extra[:start])[:remaining]
    data = dict(at=now.isoformat(), core=len(core), requested=len(extra), received=0,
                bars=0, changes=0, errors=[], batches=0, status='started')
    _write_json(path,data)
    for i in range(0,len(extra),yz.UPSTREAM_BATCH):
        chunk = extra[i:i+yz.UPSTREAM_BATCH]
        at = datetime.now(SH)
        if not session(at) or at.date()!=now.date():
            break
        data['batches'] += 1
        try:
            async with asyncio.timeout(12):
                series = await yz.fetch_minutes(chunk,day,at)
            if not series:
                data['errors'].append('empty_batch')
                break
            received = datetime.now(SH)
            changes = await yz.publish_public('youzi',yz.SOURCE_API,series,day,received)
            data['changes'] += sum(changes.values())
            data['received'] += sum(bool(rows) for rows in series.values())
            data['bars'] += sum(map(len,series.values()))
        except Exception as exc:
            data['errors'].append(type(exc).__name__)
    data.update(status='received' if data['received']==len(extra) else 'partial',
                finished_at=datetime.now(SH).isoformat())
    _write_json(path,data)
    return data


async def main(pid,once):
    root = Path(os.environ.get('GUANMAI_HEALTH_ROOT',Path.home()/'.local/share/guanmai/health'))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    today = datetime.now(SH).date()
    with (root/'auction-minute-bridge.lock').open('a') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            while Path(f'/proc/{pid}').exists():
                now = datetime.now(SH)
                if now.date()!=today or now.strftime('%H:%M')>'15:00':
                    break
                try:
                    result = await run_once(now,root/'auction-minute-bridge.json')
                except Exception as exc:
                    result = dict(status='error',reason=type(exc).__name__)
                if once or result['status']!='closed':
                    print(json.dumps(result),flush=True)
                if once:
                    return
                due = now.replace(second=24,microsecond=0)
                if (due-now).total_seconds()<1 or result['status'] not in ('closed','cooldown'):
                    due += timedelta(minutes=1)
                if result.get('at'):
                    due = max(due, datetime.fromisoformat(result['at'])+timedelta(seconds=60))
                await asyncio.sleep(max(1,(due-datetime.now(SH)).total_seconds()))
        finally:
            await youzi.close()
            await yz.engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--until-pid-exits',type=int,required=True)
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    asyncio.run(main(args.until_pid_exits,args.once))
