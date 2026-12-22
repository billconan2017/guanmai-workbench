"""Temporary local handoff during an intraday deployment. No upstream access.

Follow new mood snapshots only until the old 8899 process exits. The next
normal process publishes in the collector itself. No trading API is called.
"""
import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.chart_feed.market_snapshots import SnapshotStore
from app.chart_feed.panel_windows import read_latest, session_minutes
from app.database import engine
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar
from app.services.pool_receipts import publish_pools, checked_pools
from sqlalchemy.exc import SQLAlchemyError


async def follow(pid):
    started = datetime.now(SH)
    store = SnapshotStore()
    print('Pool handoff', started.isoformat(), 'observe' if not pid else 'until PID exits', pid)
    last = None
    confirmed = None
    while not pid or Path(f'/proc/{pid}').exists():
        now = datetime.now(SH)
        day = now.date().isoformat()
        if session_minutes(now):
            try:
                if confirmed != day:
                    if day not in await stored_calendar():
                        if not pid:
                            print('No confirmed trading day.')
                            return
                        await asyncio.sleep(60)
                        continue
                    confirmed = day
                state = read_latest(store.root, day).get('mood-snapshot', {})
                slot = state.get('slot')
                attempt = quote_time(state.get('attempt_at'))
                if (slot and attempt and slot == attempt.strftime('%H%M') and attempt != last
                        and (not pid or attempt >= started)):
                    panel = store.read('mood-snapshot', day, intraday_only=True)
                    if not pid:
                        print('verified', list(checked_pools(day, panel, state, now)))
                        return
                    updated = await publish_pools(day, panel, state)
                    print(json.dumps(dict(day=day, slot=slot, published=updated), ensure_ascii=False))
                    last = attempt
            except (ValueError, TypeError, OSError, SQLAlchemyError, TimeoutError) as exc:
                print('Receipt error', type(exc).__name__)
                await asyncio.sleep(5)
        if not pid:
            return
        await asyncio.sleep(2 if session_minutes(now) else 20)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--until-pid-exits', type=int)
    try:
        await follow(parser.parse_args().until_pid_exits)
    finally:
        await engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
