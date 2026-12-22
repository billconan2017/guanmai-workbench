"""Indexed chart-only quotes and exact counter pairs from live Youzi receipts.

No market-minute, gate, calibration, candle or order writes.  Incoming packets
are expanded once in the collector, never per symbol on an HTTP request.
"""
import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3

from sqlalchemy import text

from app.database import engine
from app.liangmai.bar_units import sampled_delta, snapshot_lots
from app.market_hours import time_grid
from app.services.data_evidence import SH, quote_time
from .validation import finite

API = 'market_snapshot_youzi'
OPENING_API = 'youzi_auction_snapshot'
# 13:00 is a genuine exchange snapshot minute, although the first
# end-labelled chart candle after lunch is 13:01.
CLOCK = frozenset(time_grid(1)) | {'13:00'}


def path_for(day):
    root = Path(os.getenv('GUANMAI_CHART_ROOT', Path.home()/'.local/share/guanmai/warehouse/chart_bars'))
    return Path(os.getenv('GUANMAI_MERGE_ROOT',root.parent/'derived'))/'price_dots'/f'{date.fromisoformat(day)}.sqlite3'


def stored_ids(day):
    path = path_for(day)
    if not path.exists():
        return set()
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='receipt'").fetchone():
            return set()
        return {r[0] for r in db.execute('SELECT id FROM receipt')}


def index_receipt(day, evidence_id, received, payload, *, indexed_at=None):
    received = quote_time(received)
    if not received or received.date().isoformat()!=day:
        raise ValueError('wrong receipt day')
    if isinstance(payload,str):
        payload=json.loads(payload)
    if not isinstance(payload,list):
        raise ValueError('expected list of snapshot observations')
    rows, stamps, counters = {}, {}, {}
    indexed = quote_time(indexed_at) if indexed_at is not None else received
    for row in payload:
        if not isinstance(row,dict) or row.get('src')!='youzi':
            continue
        code, raw = str(row.get('dm') or ''), row.get('t')
        if not re.fullmatch('[0-9]{6}',code) or not isinstance(raw,str):
            continue
        if raw not in stamps:
            stamp=quote_time(raw)
            stamps[raw]=(stamp.isoformat() if stamp and stamp.date().isoformat()==day
                         and stamp.strftime('%H:%M') in CLOCK
                         and 0 <= (received-stamp).total_seconds() <= 120 else None)
        src=stamps[raw]
        price, base=finite(row.get('p')), finite(row.get('yc'))
        if not src or not price or price<=0 or (code in rows and rows[code][0]>=src):
            continue
        rows[code]=(src,price,base if base and base>0 else None)
        counters.pop(code,None)
        # Never restore a quantity by replaying old price dots. Liangmai can
        # round to 100 lots, so paired, same-feed counters need their own clock.
        stamp=quote_time(src)
        qty,amount=finite(row.get('v')),finite(row.get('amt'))
        if (indexed and received<=indexed<stamp.replace(second=0,microsecond=0)+timedelta(minutes=2)
                and (received-stamp).total_seconds()<=90 and base and base>0
                and qty and qty>0 and snapshot_lots(price,qty,amount)==qty):
            counters[code]=(qty,amount)
    return _persist(day, evidence_id, received, indexed, rows, counters)


def index_opening(day, evidence_id, received, payload, *, indexed_at=None):
    """Only a pre-open, same-day 09:25 execution can anchor continuous trading.

    Keep its own receipt and index clocks. It never becomes a price point or
    substitutes for any minute. A later archive cannot repair a live receipt.
    """
    received = quote_time(received)
    indexed = datetime.now(SH) if indexed_at is None else quote_time(indexed_at)
    opening = quote_time(day+' 09:30:00')
    if not received or not indexed or not (
            opening-timedelta(minutes=5) <= received < opening
            and received <= indexed < opening+timedelta(minutes=6)):
        return 0
    if isinstance(payload, str):
        payload = json.loads(payload)
    packets = payload.get('rows') if isinstance(payload, dict) else None
    if not isinstance(packets, list):
        return 0
    rows, counters, seen = {}, {}, set()
    for row in packets:
        if not isinstance(row, dict):
            continue
        code = str(row.get('code') or '')
        if not re.fullmatch('[0-9]{6}', code):
            continue
        if code in seen:
            rows.pop(code, None)
            counters.pop(code, None)
            continue
        seen.add(code)
        stamp = quote_time(row.get('uptime'))
        if not stamp or not opening-timedelta(minutes=5) <= stamp <= received or stamp.minute != 25:
            continue
        price, base = finite(row.get('price')), finite(row.get('prev_close'))
        lots, amount = finite(row.get('volume')), finite(row.get('amount'))
        # Single matching price. Whole-lot rounding can hide at most 50 shares.
        if (not base or base <= 0 or not price or price != finite(row.get('open'))
                or not lots or snapshot_lots(price, lots, amount) != lots
                or abs(amount - price*100*lots) > price*50+0.01):
            continue
        rows[code] = (stamp.isoformat(), price, base)
        counters[code] = (lots, amount)
    if indexed_at is None:
        # Do not backdate a long queue, query or decode to the scheduler tick.
        indexed = datetime.now(SH)
        if indexed >= opening+timedelta(minutes=6):
            return 0
    return _persist(day, evidence_id, received, indexed, rows, counters)


def _persist(day, evidence_id, received, indexed, rows, counters):
    path=path_for(day)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE IF NOT EXISTS receipt(id INTEGER PRIMARY KEY,received TEXT,n INTEGER)')
        db.execute('''CREATE TABLE IF NOT EXISTS dot(code TEXT,id INTEGER,src TEXT,p REAL,pc REAL,
                      PRIMARY KEY(code,id)) WITHOUT ROWID''')
        db.execute('''CREATE TABLE IF NOT EXISTS quote_counter(code TEXT,id INTEGER,lots REAL,yuan REAL,
                      indexed TEXT,PRIMARY KEY(code,id)) WITHOUT ROWID''')
        if not db.execute('INSERT OR IGNORE INTO receipt VALUES(?,?,?)',
                          (evidence_id,received.isoformat(timespec='microseconds'),len(rows))).rowcount:
            return 0
        db.executemany('INSERT INTO dot VALUES(?,?,?,?,?)',
                       ((code,evidence_id,*data) for code,data in rows.items()))
        if counters:
            at=indexed.isoformat(timespec='microseconds')
            db.executemany('INSERT INTO quote_counter VALUES(?,?,?,?,?)',
                           ((code,evidence_id,*data,at) for code,data in counters.items()))
    return len(rows)


async def refresh(now):
    day=now.astimezone(SH).date().isoformat()
    done=await asyncio.to_thread(stored_ids,day)
    # Don't use MAX(id) as a watermark: transactions may commit out of order.
    async with engine.connect() as c:
        pending=(await c.execute(text("""SELECT id FROM wb_evidence_history
            WHERE api=:api AND trade_date=:d AND status='ready' AND fetched_at<=:at
            ORDER BY id DESC"""),dict(api=API,d=day,at=now))).scalars().all()
    added=0
    for eid in pending:
        if eid in done:
            continue
        async with engine.connect() as c:
            packet=(await c.execute(text("""SELECT fetched_at,payload::text FROM wb_evidence_history
                WHERE id=:id AND api=:api AND trade_date=:d AND status='ready' AND fetched_at<=:at"""),
                dict(id=eid,api=API,d=day,at=now))).first()
        if packet:
            added+=await asyncio.to_thread(index_receipt,day,eid,*packet,indexed_at=now)
    # Read the existing local auction receipt once. Do this after the minute
    # index to keep live quote receipt latency independent of auction decoding.
    opening = quote_time(day+' 09:30:00')
    if opening <= now < opening+timedelta(minutes=6):
        async with engine.connect() as c:
            anchor = (await c.execute(text("""SELECT id,fetched_at,
                CASE WHEN id <> ALL(CAST(:done AS bigint[])) THEN payload::text END
                FROM wb_evidence_history WHERE api=:api AND trade_date=:d AND status='ready'
                AND fetched_at>=:first AND fetched_at<:opening ORDER BY fetched_at,id LIMIT 1"""),
                dict(api=OPENING_API, d=day, done=list(done), first=opening-timedelta(minutes=5),
                     opening=opening))).first()
        if anchor and anchor[2]:
            await asyncio.to_thread(index_opening, day, *anchor)
    return added


def read(code, now):
    day=now.astimezone(SH).date().isoformat()
    path=path_for(day)
    if not path.is_file():
        return {}
    points={}
    auction=None
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.025)) as db:
        has_qty=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quote_counter'").fetchone()
        fields='lots,yuan,indexed' if has_qty else 'NULL,NULL,NULL'
        join='LEFT JOIN quote_counter USING(code,id)' if has_qty else ''
        query=f"""SELECT src,received,p,pc,{fields} FROM dot JOIN receipt USING(id) {join}
                  WHERE code=? AND received<=? ORDER BY src,received,id"""
        until=now.astimezone(SH).isoformat(timespec='microseconds')
        for src,received,p,pc,lots,yuan,indexed in db.execute(query,(code,until)):
            hm=src[11:16]
            if hm == '09:25':
                if indexed and indexed <= until:
                    auction = dict(code=code, date=day, source=OPENING_API, source_at=src,
                                   observed_at=received, previous_close=pc, counter_lots=lots,
                                   counter_yuan=yuan, counter_indexed_at=indexed)
                continue
            points[hm]=dict(code=code,date=day,time=day+' '+hm+':00',frequency='1m',src='youzi',
                source=API,source_at=src,observed_at=received,price_kind='sampled_quote',
                close=p,previous_close=pc,open=None,high=None,low=None,repeat_lag_seconds=0,
                volume_lots=None,amount_yuan=None,cumulative_amount_yuan=None,
                cumulative_volume_lots=None,avg_price=None)
            if indexed and indexed<=until:
                points[hm].update(counter_lots=lots,counter_yuan=yuan,counter_indexed_at=indexed)
    if auction and '09:30' in points:
        points['09:30']['counter_auction'] = auction
    return points


def turnover(dots, started, ended):
    """One continuous line of full-precision samples, including the preceding base."""
    step=timedelta(minutes=1)
    if not dots or ended-started not in (step,5*step) or ended.date()!=started.date():
        return None
    # Lunch has no 12:59 quote. Only a verified 11:30 closing counter from
    # this same security and feed may serve as the afternoon opening base.
    baseline = (started.replace(hour=11,minute=30)
                if started.strftime('%H:%M')=='13:00' else started-step)
    opening = started.strftime('%H:%M') == '09:30' and ended-started == 5*step
    if opening:
        baseline = started-5*step
    values=[]
    for t in [baseline, *(started+i*step for i in range((ended-started)//step))]:
        anchor = opening and t == baseline
        p = dots.get('09:30', {}).get('counter_auction') if anchor else dots.get(t.strftime('%H:%M'))
        if (not p or p.get('counter_lots') is None or p.get('counter_yuan') is None
                or p.get('source') != (OPENING_API if anchor else API) or p.get('date')!=t.date().isoformat()
                or not p.get('previous_close')):
            return None
        source, received = quote_time(p.get('source_at')), quote_time(p.get('observed_at'))
        indexed = quote_time(p.get('counter_indexed_at'))
        if (not source or not received or not indexed or source.replace(second=0,microsecond=0) != t
                or not source <= received <= indexed or (anchor and received >= started)):
            return None
        if values:
            prev=values[-1]
            if (p['code']!=prev['code'] or p['previous_close']!=prev['previous_close']
                    or p['counter_lots']<prev['counter_lots'] or p['counter_yuan']<prev['counter_yuan']):
                return None
        values.append(p)
    first,last=values[0],values[-1]
    amount=round(last['counter_yuan']-first['counter_yuan'],2)
    v=sampled_delta(first['counter_lots'],last['counter_lots'],amount)
    if v is None or (opening and (v <= 0 or amount <= 0)):
        return None
    seen = max(max(quote_time(p['observed_at']), quote_time(p['counter_indexed_at'])) for p in values)
    result = dict(v=v,amount=amount,counter_source=API,counter_from=first['source_at'],
                  counter_at=last['source_at'],counter_seen=seen.isoformat(timespec='microseconds'),
                  counter_base=first['previous_close'])
    if opening:
        result.update(counter_anchor_source=OPENING_API, counter_anchor_received=first['observed_at'],
                      counter_scope='continuous_excluding_opening_auction')
    return result
