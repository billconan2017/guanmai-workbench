"""Recheck missing native bars on session boundaries, without trading or backdating."""
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.database import engine
from app.services import quote_calibrate as cal
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar


async def main():
    clock=datetime.now(SH)
    day=clock.date().isoformat()
    calendar=await stored_calendar()
    if day not in calendar or not cal.repair_session(clock):
        return
    pool,_=await cal.candidates(clock,max((d for d in calendar if d<day),default=None))
    due=set(cal.due_minutes(clock))
    async def report():
        candles=await cal.read_minutes(pool,day,datetime.now(SH))
        gaps={code:len(due-{quote_time(r['t']) for r in candles[code]}) for code in pool}
        return dict(missing=sum(gaps.values()),incomplete=sum(v>0 for v in gaps.values()))
    before=await report()
    if before['missing']:
        await cal.collect(clock,settle=True)
    print(json.dumps(dict(day=day,at=clock.isoformat(),symbols=len(pool),per_symbol=len(due),
                          before=before,after=await report(),wire_starts=len(cal.attempted))))


async def run():
    try:
        await main()
    finally:
        await cal.liangmai.close()
        await engine.dispose()


if __name__=='__main__':
    asyncio.run(run())
