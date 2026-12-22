"""Scheduled local receipts check. Does not call market or trading APIs."""
import asyncio
from datetime import datetime
import os
from pathlib import Path
import subprocess

if 'GUANMAI_STATE' in os.environ:
    os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))

from app.database import engine
from app.services.data_evidence import SH
from app.services.session_collection import save
from app.services.session_watch import HEALTH, inspect, latest


async def run():
    now=datetime.now(SH)
    last=latest()
    try:
        record=await inspect(now)
    except Exception as exc:
        record=dict(day=now.date().isoformat(), at=now.isoformat(),status='error',
                    issues=['本地换日检查异常 '+type(exc).__name__])
    finally:
        await engine.dispose()
    save(HEALTH/'sessions'/record['day']/(now.strftime('%H%M')+'.json'),record)
    save(HEALTH/'session-watch.json',record)
    print(record,flush=True)
    if record['issues'] and (record['issues']!=last.get('issues') or last.get('day')!=record['day']):
        try:
            subprocess.run(['notify-send','观脉 · 数据检查',' / '.join(record['issues'])],check=False,timeout=5)
        except (OSError,subprocess.TimeoutExpired):
            print('Desktop notification unavailable',flush=True)
    if record['status']=='error':raise SystemExit(1)


if __name__=='__main__':asyncio.run(run())
