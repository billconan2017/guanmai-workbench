"""Inspect P0 using only local market data, the actual screen API and its clock.

Run under the service's PG_* settings with PYTHONPATH=backend. Use --session pm
for an afternoon-only coverage window. Files are written atomically.
"""
import argparse
import asyncio
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.request import urlopen

from sqlalchemy import text
from app.database import engine
from app.liangmai.parsing import records, snapshot_records
from app.services.data_evidence import SH, quote_time
from app.services.minute_bars import bars5
from app.services.workbench import code_of


async def inspect(day, session, base):
    checked = datetime.now(SH)
    start_time = time(13) if session=='pm' else time(9,35)
    end_time = time(15) if session=='pm' else time(11,30)
    start = datetime.combine(day, start_time, SH)
    end = min(datetime.combine(day,end_time,SH), checked)
    async with engine.connect() as conn:
        master = (await conn.execute(text("""
          SELECT payload FROM wb_evidence WHERE api='basic_stock_list' AND trade_date=:day
            AND status in ('ready','local')
        """), {"day":str(day)})).scalar()
        codes = {code_of(r) for r in records(master)} - {None,''}
        # Deliberate all-quality inventory alongside the separately filtered valid A-share count.
        rows = (await conn.execute(text("""
          SELECT m.minute, count(*) AS raw_rows, count(distinct m.code) AS unique_codes,
              count(*) FILTER(WHERE m.quality='ok' AND m.code=ANY(CAST(:codes AS varchar[]))) AS valid_a_shares
          FROM wb_market_minute m WHERE m.trade_date=:day AND m.minute>=:start AND m.minute<:end
          GROUP BY m.minute ORDER BY m.minute
        """), {"day":day,"start":start,"end":end,"codes":list(codes)})).mappings().all()
        # Keep missing source minutes visible; never join non-adjacent minute buckets.
        minutes = {r["minute"]:dict(r) for r in rows}
        coverage = []
        streak = []
        first_three = []
        current = start
        while current <= end.replace(second=0,microsecond=0) and current < datetime.combine(day,end_time,SH):
            row = minutes.get(current, {"raw_rows":0,"unique_codes":0,"valid_a_shares":0})
            item = {"minute":current.isoformat(),**{k:row[k] for k in ("raw_rows","unique_codes","valid_a_shares")}}
            coverage.append(item)
            if item["valid_a_shares"]>=4500:
                streak.append(item)
                if len(streak)==3 and not first_three:
                    first_three=streak.copy()
            else:
                streak=[]
            current += timedelta(minutes=1)
        probes=[]
        for hm in ("09:36","09:41","09:46"):
            at=datetime.combine(day,time.fromisoformat(hm),SH)
            batch=(await conn.execute(text("""
              SELECT fetched_at,payload FROM wb_evidence_history
              WHERE trade_date=:day AND api='market_snapshot_all' AND status IN ('ready','local')
                AND fetched_at<=:at ORDER BY fetched_at DESC,id DESC LIMIT 1
            """), {"day":str(day),"at":at})).mappings().first()
            quote = next((r for r in snapshot_records(batch["payload"]) if r['code']=='600198'),{}) if batch else {}
            source = quote_time(quote.get("t"))
            bars = await bars5('600198',str(day),at)
            last = bars[-1] if bars else None
            bar_time=quote_time(last['t']) if last else None
            probes.append({"as_of":at.isoformat(),"bar":last,"snapshot_source_at":source,
                           "batch_received_at":batch["fetched_at"] if batch else None,
                           "snapshot_age_at_probe_seconds":(at-source).total_seconds() if source else None,
                           "bar_age_at_probe_seconds":(at-bar_time).total_seconds() if bar_time else None,
                           "bar_vs_snapshot_seconds":abs((bar_time-source).total_seconds()) if source and bar_time else None})
    with urlopen(base.rstrip("/")+"/api/workbench/screen?phase=live&day="+str(day),timeout=15) as result:
        screen = json.load(result)
    current_coverage = screen['market_minute_coverage']
    return {"checked_at":checked,"session":session,"day":str(day),"universe_n":len(codes),
            "minutes":coverage,"first_three_consecutive":first_three,"bars_600198":probes,
            "screen_coverage":current_coverage,"screen_rows":len(screen["rows"])}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day",type=date.fromisoformat,required=True)
    parser.add_argument("--session",choices=("am","pm"),required=True)
    parser.add_argument("--base",default="http://127.0.0.1:8899")
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    res=asyncio.run(inspect(args.day,args.session,args.base))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    tmp=args.output.with_suffix('.tmp')
    tmp.write_text(json.dumps(res,ensure_ascii=False,default=str,indent=2))
    tmp.replace(args.output)
    for key in ('checked_at','first_three_consecutive','bars_600198','screen_coverage'):
        print(key,json.dumps(res[key],default=str,ensure_ascii=False))
