"""Read-only F acceptance: dated universes, primary coverage, and replayed closing valuation."""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
from dotenv import load_dotenv
from pydantic_core import from_json

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
load_dotenv(Path(os.environ.get('GUANMAI_CONFIG',Path.home()/'.config/guanmai/runtime.env')))
if 'GUANMAI_STATE' in os.environ:
    os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))
from sqlalchemy import text
from app.database import engine
from app.chart_feed.store import ParquetStore
from app.services import daily_warehouse as daily
from app.services.data_evidence import SH,quote_time
from app.services.market_session import stored_calendar
from app.services.history_repair import atomic_file
from backfill_local_history import dated_directory


def yuan(value):
    return Decimal(str(value)).quantize(Decimal('.01'))


def closing_rows(code,day):
    bars=ParquetStore().read_frequency(code,day,'1m')
    valid=[(at,b) for b in bars if (at:=quote_time(b.get('time'))) and at.date().isoformat()==day
           and at.strftime('%H:%M')<='15:00' and b.get('close') and b['close']>0]
    last,bar=max(valid,key=lambda pair:pair[0]) if valid else (None,{})
    ok=bool(last and last.strftime('%H:%M')>='14:55')
    return dict(code=code,rows=len(valid),end=last.isoformat() if last else None,close=bar.get('close'),
                eligible=ok,status='已核' if ok else f"待核（末条 {last.strftime('%H:%M') if last else '缺失'}）")


async def settlement(day):
    async with engine.connect() as c:
        raw=await c.scalar(text('SELECT payload FROM wb_sim_days WHERE day=:d'),dict(d=day))
        prior=await c.scalar(text('SELECT payload FROM wb_sim_days WHERE day<:d ORDER BY day DESC LIMIT 1'),dict(d=day))
        orders=await c.scalar(text("SELECT state->'orders' FROM wb_sim_account WHERE id=1"))
    if not raw or not prior or not orders:
        return dict(day=day,status='待核（缺历史记录）')
    shares=Counter()
    for o in orders:
        if o['at'][:10]<=day:
            shares[o['code']]+=o['shares']*(1 if o['side']=='buy' else -1)
    close_positions={k:v for k,v in shares.items() if v}
    marked=set(close_positions)
    for section in (raw.get('valuation_checks') or {}).values():
        marked.update(section)
    checks=[closing_rows(code,day) for code in sorted(marked)]
    prices={r['code']:r['close'] for r in checks if r['eligible']}
    ok=bool(checks) and all(r['eligible'] for r in checks) and min(shares.values(),default=0)>=0 and len(close_positions)==raw.get('positions')
    cash=yuan(raw['cash'])
    equity=cash+sum(yuan(prices[code])*count for code,count in close_positions.items()) if ok else None
    pnl=equity-yuan(prior['equity']) if ok else None
    sales=[o for o in orders if o['at'][:10]==day and o['side']=='sell']
    realized=sum((yuan(o['pnl']) for o in sales),Decimal()) if ok and all('pnl'in o for o in sales) else None
    return dict(day=day,status='已核' if ok else '待核',checks=checks,at_close=close_positions,
                archived_equity=raw['equity'],replayed_equity=float(equity) if equity is not None else None,
                marked_daily_pnl=float(pnl) if pnl is not None else None,
                realized_sales_pnl=float(realized) if realized is not None else None,actual_sales=len(sales),
                agrees_with_archive=ok and equity==yuan(raw['equity']) and pnl==yuan(raw['daily_pnl']) and realized==yuan(raw['realized_pnl']))


async def run(args):
    days=sorted(d for d in await stored_calendar() if args.start<=d<=args.end)
    dated={d:await dated_directory(d) for d in days}
    present=defaultdict(set)
    counted=0
    with closing(sqlite3.connect((daily.ROOT/'daily_unified.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
        for code,payload in db.execute("SELECT code,payload FROM series WHERE adjustment='f'"):
            counted+=1
            for bar in from_json(payload,cache_strings=False):
                if bar['t'] in dated and (bar.get('c') or 0)>0:
                    present[bar['t']].add(code)
    table=[]
    for d in days:
        source,universe=dated[d]
        n=len(present[d]&universe)
        table.append(dict(day=d,roster_day=source,primary_with_bar=len(present[d]),primary_total=counted,
                          dated_roster=len(universe),matched=n,coverage_pct=round(n*100/len(universe),2),
                          missing_codes=sorted(universe-present[d])))
    result=dict(as_of=datetime.now(SH).isoformat(),basis='仅实际前复权主序列日线，不含独立窗口或豁免',dates=table,
                settlement=await settlement(args.settlement))
    plan_path=args.output.parent/'plan.json'
    journal_path=args.output.parent/'progress.sqlite3'
    if plan_path.is_file() and journal_path.is_file():
        plan=json.loads(plan_path.read_text())
        with closing(sqlite3.connect(journal_path.as_uri()+'?mode=ro',uri=True)) as progress:
            current=dict(progress.execute('SELECT code,status FROM jobs WHERE dataset=? AND start=? AND end=?',
                                         ('single_qfq_revision',plan['start'],plan['end'])))
        result['queue']={key:dict(Counter(current.get(code,'pending') for code in codes))
                         for key,codes in plan['groups'].items()}
        old_path=daily.ROOT/'history_repair/progress.sqlite3'
        if old_path.is_file():
            with closing(sqlite3.connect(old_path.as_uri()+'?mode=ro',uri=True)) as old:
                result['former_retry_remaining']=[r[0] for r in old.execute("SELECT code FROM jobs WHERE dataset='kline_vip_history' AND start='2026-09-22' AND end='2026-11-30' AND status='retry' ORDER BY code")]
    with atomic_file(args.output) as tmp:tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print([(r['day'],r['matched'],r['dated_roster'],r['coverage_pct']) for r in table])
    print(json.dumps(result['settlement'],ensure_ascii=False))

if __name__=='__main__':
    p=argparse.ArgumentParser()
    for name in ('start','end','settlement'):p.add_argument('--'+name,required=True)
    p.add_argument('--output',type=Path,required=True)
    asyncio.run(run(p.parse_args()))
