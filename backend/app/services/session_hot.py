"""Single-worker, display-only cache. Durable receipts always precede publication.

One market snapshot plus a bounded number of subscribed charts; the raw minute
store is the archive. Nothing here supplies execution inputs or fabricates bars
from quotes. Times are Shanghai exchange right labels, as in /intraday.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from contextlib import contextmanager
from datetime import datetime
from math import isfinite
import time

from app.chart_feed.reader import stream_event
from app.services.data_evidence import SH, quote_time
from app.liangmai.parsing import number, snapshot_records
from app.liangmai.snapshot_circuit import A_SHARE_PREFIXES


def market_rows(data, now):
    """Small whitelisted quote records only. Never copy cumulative volume into a candle."""
    rows = {}
    for row in snapshot_records(data):
        code, stamp = row['code'], quote_time(row.get('t'))
        price = number(row.get('p'))
        if (not code.startswith(A_SHARE_PREFIXES) or not stamp or stamp.date()!=now.date()
                or stamp>now or price is None or not isfinite(price) or price<=0):
            continue
        key = stamp.isoformat()
        if code not in rows or key>rows[code]['source_at']:
            rows[code] = dict(code=code, price=price, pct=number(row.get('pc')), source_at=key)
    return rows


def _bucket(key, width):
    # Continuous trading (start, end]; neither auction nor lunch counts as a minute.
    minute = int(key[11:13])*60 + int(key[14:16])
    for base in (570,780):
        if base < minute <= base+120:
            end = base + (minute-base+width-1)//width*width
            return key[:10]+f' {end//60:02}:{end%60:02}:00'
    return None


def _aggregate(end, rows, width):
    # Strict aggregates must never contain an interpolated price, public
    # backfill, or an OHLC reconstructed from a sampled close.
    items = [r for r in rows if r.get('quality') in (None,'ok','calibrated','verified')
             and r.get('price_kind') not in ('sampled_quote','native_close','public_minute')
             and all(isinstance(r.get(k),(int,float)) and isfinite(r[k]) and r[k]>0
                     for k in ('open','high','low','close'))]
    if not items:
        return None
    def total(field):
        values = [r.get(field) for r in items]
        if all(isinstance(v,(int,float)) and isfinite(v) and v>=0 for v in values):
            return sum(values)
        return None
    return dict(time=end, date=end[:10], code=items[0]['code'], frequency=f'{width}m',
                open=items[0]['open'], high=max(r['high'] for r in items),
                low=min(r['low'] for r in items), close=items[-1]['close'],
                volume_lots=total('volume_lots'), amount_yuan=total('amount_yuan'),
                bars=len(items), complete=len(items)==width, partial=len(items)!=width,
                source_at=items[-1].get('source_at') or items[-1]['time'],
                source='+'.join(dict.fromkeys(r.get('source') or 'local' for r in items)))


class Topic:
    def __init__(self, widths=(5,15)):
        self.listeners = 0
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.checked = -float('inf')
        self.present = None
        self.replay = deque(maxlen=16)
        self.aggregates = {w:{} for w in widths}

    def invalidate(self):
        self.checked = -float('inf')
        self.wake.set()
        self.wake = asyncio.Event()

    def replace(self, snap):
        """Retain only changed rows. A format change or bulk rewrite resets replay."""
        prior = self.present
        event = stream_event(prior,snap)
        if not event:
            return
        kind, patch = event
        if kind=='snapshot' or len(patch['rows'])>24:
            self.replay.clear()
        else:
            self.replay.append(patch)
        self.present = snap
        if snap.get('frequency')!='1m':
            self.aggregates = {w:{} for w in self.aggregates}
            return
        changed = {r['time'] for r in patch['rows']} | set(patch.get('removed',()))
        if not changed:
            return
        for width, buckets in self.aggregates.items():
            groups = {end:[] for key in changed if (end:=_bucket(key,width))}
            for row in snap['rows']:
                end = _bucket(row['time'],width)
                if end in groups:
                    groups[end].append(row)
            for end, rows in groups.items():
                value = _aggregate(end,rows,width)
                if value is None:
                    buckets.pop(end,None)
                else:
                    buckets[end] = value

    def since(self, cursor):
        if not self.present or cursor==self.present['version']:
            return []
        for index in range(len(self.replay)-1,-1,-1):
            if self.replay[index]['base']==cursor:
                return [('bars',p) for p in list(self.replay)[index:]]
        return [('snapshot',self.present)]

    async def refresh(self, read, interval):
        # Coalesce page subscribers and keep polling off the browser. The
        # local safety read also observes independent file/PG writers.
        async with self.lock:
            now = time.monotonic()
            if now-self.checked>=interval:
                self.checked=now
                try:
                    snap=await read()
                    self.replace(snap)
                except BaseException:
                    self.checked=-float('inf')
                    raise


class SessionHot:
    def __init__(self,clock=None,capacity=32):
        self.clock=clock or (lambda:datetime.now(SH))
        self.capacity=capacity
        self.expiry=None
        self.clear()

    def clear(self):
        if self.expiry:
            self.expiry.cancel()
            self.expiry=None
        for topic in getattr(self,'topics',{}).values():
            topic.invalidate()
        self.day=None
        self.topics=OrderedDict()
        self.market={}
        self.source=None

    def valid(self,day):
        now=self.clock()
        current=now.date().isoformat()
        if self.day!=current or now.hour>=15:
            if self.day is not None:
                self.clear()
            if now.hour>=15 or now.weekday()>=5 or str(day)!=current:
                return False
            self.day=current
            try:
                loop=asyncio.get_running_loop()
            except RuntimeError:
                loop=None
            if loop:
                end=now.replace(hour=15,minute=0,second=0,microsecond=0)
                self.expiry=loop.call_later((end-now).total_seconds(), self.clear)
        return str(day)==current and now.weekday()<5

    @contextmanager
    def subscribe(self,day,code):
        if not self.valid(day):
            yield None
            return
        if code and code not in self.topics and len(self.topics)-int(None in self.topics)>=self.capacity:
            idle=next((c for c,t in self.topics.items() if c and not t.listeners),None)
            if idle is None:
                yield None
                return
            del self.topics[idle]
        topic=self.topics.setdefault(code,Topic())
        self.topics.move_to_end(code)
        topic.listeners+=1
        try:
            yield topic
        finally:
            topic.listeners-=1

    def invalidate(self,day,codes):
        if not self.valid(day):
            return
        for raw in codes:
            topic=self.topics.get(str(raw).split('.')[0])
            if topic:
                topic.invalidate()

    def publish(self,day,quotes,source):
        if not self.valid(day):
            return
        if quotes:
            self.market=quotes
            self.source=source
        # Empty/error leaves the last *dated* quotes intact and wakes the
        # status stream to propagate the actual circuit/age immediately.
        for topic in self.topics.values():
            topic.invalidate()

    def bars(self,day,code,period):
        if not self.valid(day):
            return None
        topic=self.topics.get(str(code).split('.')[0])
        if not topic or not topic.listeners or not topic.present or topic.present['frequency']!='1m':
            return None
        if period=='1m':
            return list(topic.present['rows'])
        if period in ('5m','15m'):
            by_end=topic.aggregates[int(period[:-1])]
            return [by_end[t] for t in sorted(by_end)]
        return None

    def stats(self):
        return dict(day=self.day, market_codes=len(self.market),
                    symbols=sum(bool(c) and t.listeners>0 for c,t in self.topics.items()),
                    clients=sum(t.listeners for t in self.topics.values()),
                    replay_events=16, symbol_limit=self.capacity)


hot=SessionHot()


async def local_bars(day,code,period,*,reader=None):
    """Cold charts have the same SQL/file merge as SSE, without opening a subscription."""
    code=str(code).split('.')[0]
    if str(day)!=hot.clock().date().isoformat() or period not in ('1m','5m','15m','30m','60m'):
        return []
    active=hot.bars(day,code,period)
    if active:
        return active
    if reader is None:
        # Reuse the existing local reader and its singleflight, never chart-watch.
        from app.routers.chart_feed import snapshots
        reader=snapshots.read
    snap=await reader(code,str(day))
    if snap.get('date')!=str(day) or snap.get('code')!=code or snap.get('frequency')!='1m':
        return []
    if period=='1m':
        return list(snap['rows'])
    temp=Topic((int(period[:-1]),))
    temp.replace(snap)
    by_end=temp.aggregates[int(period[:-1])]
    return [by_end[t] for t in sorted(by_end)]
