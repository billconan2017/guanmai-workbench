"""Permanent market-data jobs. Dates and holidays follow the stored exchange calendar."""
import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

if 'GUANMAI_STATE' in os.environ:
    os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))

from app.services.market_session import stored_calendar
from app.services.data_evidence import SH
from app.database import engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
HEALTH = Path.home()/'.local/share/guanmai/health'


def publish(path, body):
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        json.dump(body, stream, ensure_ascii=False, indent=2, default=str)
    os.replace(stream.name, path)


async def main(job):
    from app.services import session_collection as jobs
    now = datetime.now(SH)
    days = sorted(set(await stored_calendar()))
    from app.services.session_watch import job_day
    day = job_day(job, now, days)
    if day is None:
        return
    if job == 'preopen-check':
        await jobs.preopen_check(day, days)
    elif job == 'close-minutes':
        await jobs.close_minutes(day, days)
    else:
        from app.liangmai.bucket import daily_history_window
        with daily_history_window():
            await jobs.history_backfill(day, days)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('job', choices=['close-minutes','history-backfill','preopen-check'])
    args = parser.parse_args()
    async def run():
        try:
            await main(args.job)
        finally:
            await engine.dispose()
    try:
        asyncio.run(run())
    except Exception as exc:
        if args.job == 'preopen-check':
            error=dict(ok=False,at=datetime.now(SH),reason=str(exc)[:200])
            publish(HEALTH/'preopen-error.json',error)
            status=HEALTH/'preopen.json'
            existing=json.loads(status.read_bytes()) if status.exists() else {}
            if existing.get('day')!=datetime.now(SH).date().isoformat() or existing.get('ok'):
                publish(status,error)
            subprocess.run(['notify-send','观脉盘前自检失败','请查看 health/preopen.json 与系统服务日志。'],check=False)
        raise
