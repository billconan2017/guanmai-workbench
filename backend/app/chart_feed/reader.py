"""Read-only snapshots and resumable SSE deltas. No provider or scheduler calls here."""
import asyncio
import hashlib
import json
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime

from app.services.data_evidence import SH
from .market_minutes import CALIBRATED, chart_sources, merge_batch


def digest(value):
    encoded=json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    return hashlib.blake2b(encoded,digest_size=12).hexdigest()


@dataclass
class Entry:
    versions: deque = field(default_factory=lambda: deque(maxlen=3))
    signature: tuple | None = None
    file_version: tuple | None = None
    batch: object = None
    coarse: object = None
    checked: float = 0.


class LocalSnapshots:
    """Reuse immutable revisions across readers. Catch both late inserts and corrections."""
    def __init__(self,store,read_status,max_entries=96,probe_seconds=1.0,market_reader=None):
        self.store=store
        self.read_status=read_status
        self.market_reader=market_reader
        self.max_entries=max_entries
        self.probe_seconds=probe_seconds
        self.entries=OrderedDict()
        self.locks=[asyncio.Lock() for _ in range(16)]

    async def read(self,code,day):
        key=(code,day)
        async with self.locks[hash(key)%len(self.locks)]:
            entry=self.entries.setdefault(key,Entry())
            self.entries.move_to_end(key)
            while len(self.entries)>self.max_entries:
                self.entries.popitem(last=False)
            if entry.versions and time.monotonic()-entry.checked<self.probe_seconds:
                return entry.versions[-1]
            now=datetime.now(SH)
            work = [asyncio.to_thread(self.store.intraday_version,code,day), self.read_status(code,day)]
            if self.market_reader:
                work.append(self.market_reader(code,[day],now))
            version,status,*samples=await asyncio.gather(*work)
            market = samples[0].get(day,{}) if samples else {}
            # A late native candle may replace a quote or correct OHLCV without
            # changing the last receipt clock or the number of points.
            revision = digest(market)
            hm=now.strftime('%H:%M')
            session_clock=(min(hm,'11:30') if hm<'13:00' else min(hm,'15:00')) if day==now.date().isoformat() else None
            data_version=(version,session_clock)
            signature=(data_version,revision,status.get('status'),status.get('source_time'),status.get('reason'))
            if not entry.versions or signature!=entry.signature:
                if entry.file_version!=data_version:
                    entry.batch,entry.coarse=await asyncio.to_thread(chart_sources,self.store,code,day,now)
                    entry.file_version=data_version
                batch=merge_batch(code,day,entry.batch,market,now,coarse=entry.coarse)
                rows=batch.rows if batch else []
                quality=dict(batch.quality) if batch else {}
                state=status.get('status','pending')
                # The collector can select a broader 5m partition. Display freshness
                # tracks the last visible point, not that independent choice.
                chart_last = bool(rows and ((entry.batch and entry.coarse) or
                                  rows[-1].get('price_kind') in ('sampled_quote','trade_aggregate',
                                                                  'native_close', CALIBRATED)))
                if chart_last:
                    state = 'stale' if quality.get('stale') else 'fresh'
                if not rows and state in ('fresh','stale'):
                    state='missing'
                quality['stale']=bool(rows) and (state=='stale' or bool(quality.get('stale')))
                if quality['stale'] and state=='fresh':
                    state='stale'
                collection={k:status.get(k) for k in ('source_time','checked_at','reason')}
                collection['status']=state
                if chart_last:
                    collection.update(source_time=rows[-1].get('source_at') or rows[-1]['time'],reason=None)
                if rows and not collection['source_time']:
                    collection['source_time']=rows[-1]['time']
                snap=dict(code=code,date=day,frequency=batch.frequency if batch else None,
                          rows=rows,quality=quality,collection=collection)
                # Check times can advance without any minute-price or availability change.
                snap['version']=digest([code,day,snap['frequency'],rows,quality,state,collection['reason'],collection['source_time']])
                if not entry.versions or entry.versions[-1]['version']!=snap['version']:
                    entry.versions.append(snap)
                entry.signature=signature
            latest=entry.versions[-1]
            if latest['collection']['checked_at']!=status.get('checked_at'):
                entry.versions[-1]={**latest,'collection':{**latest['collection'],'checked_at':status.get('checked_at')}}
            entry.checked=time.monotonic()
            return entry.versions[-1]

    def previous(self,code,day,version):
        entry=self.entries.get((code,day))
        return next((s for s in entry.versions if s['version']==version),None) if entry else None


def stream_event(previous,current):
    if previous and previous['version']==current['version']:
        return None
    if not previous or previous['frequency']!=current['frequency']:
        return 'snapshot',current
    old={row['time']:row for row in previous['rows']}
    new={row['time']:row for row in current['rows']}
    return 'bars',dict(code=current['code'],date=current['date'],frequency=current['frequency'],
                       base=previous['version'],version=current['version'],
                       rows=[r for t,r in new.items() if old.get(t)!=r],removed=sorted(old.keys()-new.keys()),
                       quality=current['quality'],collection=current['collection'])


def sse_packet(kind,payload):
    body=json.dumps(payload,ensure_ascii=False,separators=(',',':'),allow_nan=False)
    return f"id: {payload['version']}\nevent: {kind}\ndata: {body}\n\n"
