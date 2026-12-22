"""Daily market panels from date-checked evidence and the existing chart gateway."""
import asyncio
from threading import Lock
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.liangmai.attempt_budget import intraday_panel
from app.liangmai.parsing import number
from app.services.data_evidence import SH
from app.services.market_session import status as session_status
from app.services.pool_receipts import publish_pools
from app.services.market_panels import ARCHIVE_ONLY, AUCTION_TAIL, AUCTION_TAIL_RELEASE, CAPITAL_RATE, LATEST_ONLY, PANEL_SOURCES, RELEASE_ONLY, RELEASE_TIMES, panel_sources, build_panel, qualified_source, source_params, stock_amount_ranking, stock_ranking_gaps
from .models import check_day
from .snapshot_jobs import archive_status, auction_release
from . import panel_windows as windows
from .period_cache import request_snapshot_source, request_background_source, snapshot_flight, observe_panel_request
from .period_store import PeriodStore, _json, _replacement
from .store import _write_lock

log = logging.getLogger(__name__)
TTL = 60
SCHEMA = pa.schema([('api', pa.string()), ('fetched_at', pa.string()), ('payload', pa.large_string())])
# auction_evidence.collect stores all four opening rankings; the tail rankings
# are collected by this panel itself and have no shared evidence key.
AUCTION_KEYS = {api: 'auction_rank:' + api for api in
                ('auction_morning_grab_amount', 'auction_morning_grab_turnover',
                 'auction_morning_grab_open', 'auction_morning_grab_change')}


@dataclass
class Snapshot:
    checked_at: str
    body: dict
    sources: dict


class SnapshotStore:
    def __init__(self, root=None):
        self.root = Path(root or os.environ.get('GUANMAI_SNAPSHOT_ROOT') or PeriodStore().root.parent/'snapshots')

        self._coverage = {}
        self._coverage_lock = Lock()

    def coverage(self, name):
        # Scan just the tiny API column once. A sector's recording can start
        # later than the first stock-only partition of the same panel.
        with self._coverage_lock:
            if name not in self._coverage:
                starts = {}
                for path in sorted(self.root.glob('????-??-??/'+name+'.parquet')):
                    try:
                        with path.open('rb') as stream:
                            reader = pq.ParquetFile(stream)
                            metadata = reader.schema_arrow.metadata or {}
                            if metadata.get(b'day') != path.parent.name.encode() or metadata.get(b'name') != name.encode():
                                continue
                            for api in reader.read(columns=['api']).column('api').to_pylist():
                                starts.setdefault(api, path.parent.name)
                    except (OSError, pa.ArrowInvalid, KeyError):
                        continue
                    if len(starts) == len(PANEL_SOURCES[name]):
                        break
                self._coverage[name] = starts
            return dict(self._coverage[name])

    def path(self, name, day):
        if name not in PANEL_SOURCES:
            raise ValueError('未知市场面板')
        return self.root / check_day(day) / (name + '.parquet')

    def read(self,name,day,*,intraday_only=False):
        base=self.path(name,day)
        latest=windows.read_latest(self.root,day).get(name,{})
        slot=latest.get('slot','')
        intraday=(base.parent/'intraday'/slot/base.name) if len(slot)==4 and slot.isdigit() else None
        paths=[intraday] if intraday_only else [base.with_stem(name+'_eod'),base,intraday]
        preclose = None
        for path in paths:
            if not path or not path.is_file():
                continue
            value = self._read_path(path,name,day)
            if value is None:
                continue
            if path == base and name in windows.INTERVALS:
                observed = timestamp(value.checked_at).astimezone(SH)
                if observed.date().isoformat() == day and observed.strftime('%H:%M') < '15:35':
                    # A daytime backfill can create the old filename before close.
                    # Keep it as a dated fallback, behind the scheduled intraday feed.
                    stamps = [windows.source_time(api, rows, timestamp(received), day)[0]
                              for api, (rows, received) in value.sources.items()]
                    value.body = {**value.body, 'snapshot_kind':'intraday',
                                  'source_at':max(stamps,default=observed).isoformat()}
                    preclose = value
                    continue
            return value
        return preclose

    def _read_path(self,path,name,day):
        try:
            with path.open('rb') as stream:
                pf = pq.ParquetFile(stream)
                meta = pf.schema_arrow.metadata or {}
                if meta.get(b'schema_version') != b'1' or meta[b'name'].decode() != name or meta[b'day'].decode() != day:
                    return None
                checked = meta[b'checked_at'].decode()
                body = json.loads(meta[b'body'])
                if datetime.fromisoformat(checked).tzinfo is None or body.get('day') != day:
                    return None
                from app.datahub.parquet_query import snapshot_range
                rows = snapshot_range(name,day,day,opened=stream)
                sources = {r['api']: (json.loads(r['payload']), r['fetched_at']) for r in rows}
                if (name=='capital-flow' and CAPITAL_RATE in sources and
                        body.get('stock_ranking',{}).get('capture')=='gateway' and 'batch_complete' not in body['stock_ranking']):
                    self._restore_stock_rank(day,body,sources[CAPITAL_RATE])
                return Snapshot(checked, body, sources)
        except FileNotFoundError:
            return None
        except (pa.ArrowInvalid, OSError, KeyError, ValueError, TypeError):
            log.warning('行情面板快照无法读取 %s/%s', day, name)
            return None

    def _restore_stock_rank(self,day,body,stored):
        # Recover a previously stored full batch from its own successful gateway
        # receipt. Later attempts and their network failures belong to other runs.
        raw,received_at=stored
        received=timestamp(received_at)
        rows,ranking=stock_amount_ranking(raw,CAPITAL_RATE)
        ranking['capture']='gateway'
        for minute in (received,received-timedelta(minutes=1)):
            path=self.root/day/'intraday'/minute.strftime('%H%M')/'capital-flow-attempt.json'
            try:
                record=json.loads(path.read_bytes())['source_receipts'][CAPITAL_RATE]
                matches=(record.get('source')=='gateway' and record.get('verified') and
                         abs((timestamp(record['at'])-received).total_seconds())<1)
            except (OSError,KeyError,TypeError,ValueError):
                continue
            if matches:
                ranking['batch_complete']=record.get('raw_rows')==record.get('verified_rows')==len(raw)
                ranking['complete']=ranking['batch_complete'] and not ranking['conflict_codes']
                break
        body.update(stocks=rows,stock_ranking=ranking)
        notes=stock_ranking_gaps(CAPITAL_RATE,ranking)
        if notes:
            body['gaps']=list(dict.fromkeys([*body.get('gaps',[]),*notes]))
            body['status']='partial'

    def write(self,name,day,snapshot,*,kind=None,slot=None,create_only=False):
        legacy=self.path(name,day)
        path=legacy
        if kind=='intraday':
            path=legacy.parent/'intraday'/slot/legacy.name
        elif kind=='eod':
            path=legacy.with_stem(name+'_eod')

        path.parent.mkdir(parents=True, exist_ok=True)
        schema = SCHEMA.with_metadata(dict(schema_version='1', day=day, name=name,
            checked_at=snapshot.checked_at, body=_json(snapshot.body)))
        rows = [dict(api=api, fetched_at=stamp, payload=_json(payload))
                for api, (payload,stamp) in snapshot.sources.items()]
        table = pa.Table.from_pylist(rows, schema=schema)
        with _write_lock(path.with_suffix('.lock')):
            if create_only and (path.exists() or legacy.exists()):
                raise FileExistsError(path)
            same=kind=='eod' and legacy.is_file() and path.is_file() and legacy.samefile(path)
            with _replacement(path) as stream:
                pq.write_table(table, stream, compression='zstd')
            if kind=='eod' and (same or not legacy.exists()):
                # Old warehouse readers enumerate the original filename. Never replace a
                # pre-existing independent legacy archive or write intraday data to this alias.
                with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
                    alias=Path(scratch)/legacy.name
                    os.link(path,alias)
                    os.replace(alias,legacy)
        with self._coverage_lock:
            starts = self._coverage.get(name)
            if starts is not None:
                for api in snapshot.sources:
                    starts[api] = min(starts.get(api, day), day)


async def read_evidence(day, apis):
    keys = {AUCTION_KEYS.get(api, api): api for api in apis}
    async with engine.connect() as conn:
        records = await conn.execute(text("""SELECT api,payload,fetched_at FROM wb_evidence
              WHERE trade_date=:day AND api=ANY(:keys) AND status IN ('ready','local')"""),
              dict(day=day, keys=list(keys)))
        found={keys[r.api]:(r.payload,r.fetched_at) for r in records}
        auctions=[key for key,api in keys.items() if api in PANEL_SOURCES['auction-review']]
        if auctions:
            # A later rejected/rate-limited pull may replace wb_evidence. Preserve
            # the genuine opening receipts when rebuilding a missing partition.
            start=datetime.fromisoformat(day+'T09:25:00').replace(tzinfo=SH)
            end=start.replace(hour=9,minute=30)
            early=await conn.execute(text('''SELECT api,payload,fetched_at FROM wb_evidence_history
                WHERE trade_date=:day AND api=ANY(:apis) AND status='ready'
                  AND fetched_at>=:start AND fetched_at<:end ORDER BY fetched_at DESC'''),
                dict(day=day,apis=auctions,start=start,end=end))
            seen=set()
            for row in early:
                api=keys[row.api]
                if api not in seen and qualified_source(api,row.payload,day,row.fetched_at) is not None:
                    found[api]=(row.payload,row.fetched_at)
                    seen.add(api)
        return found


def timestamp(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return stamp.astimezone(SH) if stamp.tzinfo else stamp.replace(tzinfo=SH)


def opening_receipt(api,stamp,day):
    return api.startswith('auction_morning_') and day+' 09:25'<=timestamp(stamp).strftime('%Y-%m-%d %H:%M')<day+' 09:30'


def published_after_tail(api,stamp,day):
    # The close-cross rankings only exist after 15:10, so a later receipt is the
    # only proof that the provider had already published them.
    return api in AUCTION_TAIL and timestamp(stamp).strftime('%Y-%m-%d %H:%M') >= day+' '+AUCTION_TAIL_RELEASE


def sector_source_clock(rows, received_at, day):
    """Use the provider's time on the archived board rows, including older partitions."""
    received = timestamp(received_at)
    raw_times = {}
    for row in rows:
        raw = row.get('t')
        if raw in raw_times:
            continue
        stamp = windows.row_time({'t': raw})
        if stamp and stamp.date().isoformat() == day and stamp <= received:
            clock = str(raw)[10:].lstrip(' T').split('+')[0]
            precision = 'seconds' if clock.count(':') > 1 else 'minutes'
            raw_times[raw] = stamp.isoformat(timespec=precision)
        else:
            raw_times[raw] = None
    times = set(raw_times.values())
    if len(times) <= 1:
        return {'source_at': next(iter(times), None)}

    # For mixed batches, assign a time only if the evidence agrees for that code.
    by_code = {}
    for row in rows:
        if row.get('dm'):
            by_code.setdefault(row['dm'], set()).add(raw_times[row.get('t')])
    return {'source_at': None, 'source_at_by_code': {
        code: next(iter(stamps)) for code, stamps in by_code.items() if len(stamps) == 1 and None not in stamps}}


def sector_flow_windows(sectors, sources, day):
    """Project longer periods from the same archived rows as the 3-day series."""
    by_key = {}
    for api, kind in (('flow_csrc_industry', 'industry'), ('flow_sector_map', 'concept')):
        if api not in sources:
            continue
        rows, received_at = sources[api]
        received = timestamp(received_at)
        times = {}
        for row in rows:
            code = row.get('dm')
            if not code:
                continue
            key = (kind, code)
            # Ambiguous joins must not attach another observation's values.
            if key in by_key:
                by_key[key] = None
                continue
            raw = row.get('t')
            if raw not in times:
                times[raw] = windows.row_time({'t': raw})
            at = times[raw]
            if at and at.date().isoformat() == day and at <= received:
                by_key[key] = row

    result = []
    for sector in sectors:
        row = by_key.get((sector.get('kind'), sector.get('code')))
        periods = {}
        if (row and sector.get('window_days') == 3
                and number(row.get('net3')) == sector.get('net_inflow')
                and number(row.get('ac3')) == sector.get('change_pct')):
            for days in ('5', '10'):
                net = number(row.get('net' + days))
                change = number(row.get('ac' + days))
                if net is not None or change is not None:
                    periods[days] = {'net_inflow': net, 'change_pct': change}
        result.append({**sector, 'flow_windows': periods} if periods else sector)
    return result


def empty_auction_unconfirmed(sources, day):
    key = 'auction_one_word_limit'
    if key not in sources:
        return False
    payload, stamp = sources[key]
    if not payload.get('todayList') and timestamp(stamp).strftime('%Y-%m-%d %H:%M') < day + ' 09:27':
        return True
    if payload.get('todayList') or payload.get('date') or payload.get('tradeDate'):
        return False
    # The provider also sends three zeroes on holidays. Other morning tables
    # carry the actual session date and have already passed qualified_source.
    return not any(api.startswith('auction_morning_') for api in sources)


def history_view(name, day, body, sources):
    if name not in ('capital-flow', 'mood-snapshot', 'intraday-monitor'):
        return body
    gaps = list(body['gaps'])
    close = day + ' 15:00'
    for api, (rows, stamp) in sources.items():
        observed = timestamp(stamp).strftime('%Y-%m-%d %H:%M')
        if api.startswith('flow_'):
            # Provider stamps come as 2026-12-0815:39:57, with no separator.
            marks = [str(r.get('t') or '') for r in rows]
            marks = [m[:10]+' '+m[10:].lstrip(' T') for m in marks]
            market_times = [m[:16] for m in marks if len(m) >= 16 and m[11:13].isdigit() and m[13] == ':']
            if market_times:
                observed = min(observed, min(market_times))
        if observed < close:
            note = f'{api}：只取得 {observed} 的盘中截面，收盘数据未核实'
            if note not in gaps:
                gaps.append(note)
    if not gaps:
        return body
    return {**body, 'gaps':gaps, 'status':'partial', 'snapshot_scope':'last_available',
            'reason':'展示该交易日最后可核验的截面，详见数据缺口'}


def missing_day(name, day, reason):
    return {**build_panel(name,day,{},None), 'reason':reason}


def enqueue_backfill(name, day):
    from .snapshot_jobs import enqueue
    return enqueue(name, day)


class MarketSnapshots:
    def __init__(self, store=None, request=request_snapshot_source, evidence=read_evidence,
                 clock=None, flight=snapshot_flight, session=session_status, enqueue=enqueue_backfill,
                 pool_publisher=None):
        self.pool_publisher = pool_publisher
        self.store = store or SnapshotStore()
        self.request = request
        self.background_request=request_background_source if request is request_snapshot_source else request
        self.opening_budget=windows.opening_budget if request is request_snapshot_source else None
        from app.services.audit_samples import read as read_sample
        self.audit_sample=read_sample if evidence is read_evidence else None
        self.evidence = evidence
        self.clock = clock or (lambda: datetime.now(SH))
        self.flight = flight
        self.session = session
        self.enqueue = enqueue
        self.locks = {}

    async def get(self, name, day):
        now = self.clock()
        today = now.date().isoformat()
        # Only local disk is read on this path. No database, upstream, or wait on a job.
        def local():
            archive = archive_status(self.store.root,name,day) if day == today else None
            return self.store.read(name, day), self.store.coverage(name), archive, windows.read_latest(self.store.root,day).get(name,{})
        snapshot, starts, archive, latest = await asyncio.to_thread(local)
        historical = day < today
        sources = snapshot.sources if snapshot else {}
        holiday = date.fromisoformat(day).weekday() >= 5
        allowed = not holiday and day <= today
        if snapshot and not empty_auction_unconfirmed(sources,day):
            body = dict(snapshot.body)
            if historical:
                body = history_view(name,day,body,sources)
        else:
            sources = {}
            body = missing_day(name,day,'该日期没有本地快照')

        live_sources=body.get('snapshot_kind')=='intraday' or (
            not snapshot and day==today and name in windows.INTERVALS and now.strftime('%H:%M')<'15:35')
        active_sources=panel_sources(name,live_sources)
        archive_apis = set(active_sources) & ARCHIVE_ONLY.keys()
        dated_apis = set(active_sources) - archive_apis
        info = {}
        tail_pending = (name=='auction-review' and day==today and now.strftime('%H:%M') < AUCTION_TAIL_RELEASE)
        release=RELEASE_TIMES.get(name,'')
        pending_release=release if day==today and allowed and release and now.strftime('%H:%M')<release else None
        gaps=list(body['gaps'])
        if live_sources and not snapshot:
            gaps=build_panel(name,day,{},None,intraday=True)['gaps']
        if tail_pending:
            gaps=[g for g in gaps if g.partition('：')[0] not in AUCTION_TAIL]
        for api in active_sources:
            start = starts.get(api)
            present = api in sources
            reason = None
            if not present and api in AUCTION_TAIL and tail_pending:
                # Not a data gap: the close-cross ranking is published after 15:10.
                reason = f'{ARCHIVE_ONLY.get(api, api)}于 {AUCTION_TAIL_RELEASE} 收盘竞价排名后发布'
                info[api] = dict(present=False, not_backfillable=True, available_from=None, reason=reason)
                continue
            if not present and api in archive_apis:
                label = ARCHIVE_ONLY[api]
                if start:
                    reason = f'{label}自 {start} 起开始记录，{day} 无快照'
                else:
                    reason = f'{label}尚无已核验快照，{day} 无快照'
                if not historical and not archive:
                    if pending_release:
                        reason += f'；上游 {pending_release} 后更新'
                    else:
                        reason += ('；盘中定时采集，15:35 收盘归档' if name in windows.INTERVALS
                                   else '；交易日 15:35 归档')
                if not any(g.startswith(api+'：') for g in gaps):
                    gaps.append(f'{api}：{reason}')
            info[api] = dict(present=present,not_backfillable=api in archive_apis,
                             available_from=start,reason=reason)
            if present and api in ('flow_sector_map', 'flow_csrc_industry'):
                rows, received_at = sources[api]
                info[api].update(sector_source_clock(rows, received_at, day))
        # A pending tail ranking is an expected schedule state, not a partial panel.
        if gaps and body['status'] == 'ready':
            body = {**body,'status':'partial'}
        if name == 'capital-flow':
            if body.get('sectors'):
                body['sectors'] = sector_flow_windows(body['sectors'], sources, day)
        body = {**body, 'gaps':gaps, 'source_availability':info}
        missing = body['status'] == 'missing'
        retry_sources = dated_apis.intersection(body.get('source_errors', {}))
        retry_sources.update(body.get('pending_sources', ()))
        # A historical panel saved before a source was added (or with a failed
        # backfillable source) must still be revisited: local evidence may already
        # hold the missing board, and dated APIs accept an explicit tradeDate.
        historical_missing = historical and any(not info[api]['present'] for api in dated_apis)
        should_queue = bool(dated_apis and allowed and (missing or retry_sources or historical_missing or (
            not historical and name!='auction-review' and (now - timestamp(snapshot.checked_at)).total_seconds() >= TTL)))
        waiting_for_panel=name in windows.INTERVALS and day==today and allowed and now.strftime('%H:%M')<'15:35'
        if waiting_for_panel or pending_release:
            should_queue=False
        job = self.enqueue(name,day) if should_queue else None
        if missing:
            unavailable = not dated_apis or not allowed or bool(job and job.get('state')=='unavailable')
            if not allowed:
                reason = '所选日期休市' if holiday else '尚未到该交易日'
            elif pending_release:
                # Official clock says the panel cannot be filled yet today.
                reason=f'上游 {pending_release} 后更新，今日尚未发布'
            elif waiting_for_panel:
                interval=windows.INTERVALS[name]//60
                reason=f'盘中每 {interval} 分钟采集，今日尚无核验通过的截面'
                unavailable=False
            elif name == 'capital-flow':
                reason = info['flow_sector_map']['reason']
            else:
                reason = '正在后台补齐该交易日的可回溯行情'
            if job and job.get('reason'):
                reason = job['reason']
            start = starts.get('flow_sector_map') if name == 'capital-flow' else min(starts.values(), default=None)
            body.update(reason=reason,not_backfillable=unavailable,available_from=start)
        if archive:
            body['archive_job'] = archive
        if job:
            body['backfill'] = job
        kind=body.get('snapshot_kind','eod' if snapshot or historical or name not in windows.INTERVALS else 'intraday')
        stamp=body.get('source_at') or body.get('updated_at')
        body['source_window']=windows.window(kind,stamp,now,name,day,retry=bool(latest.get('retry_sources')))
        if name=='capital-flow' and kind=='intraday' and pending_release and name in RELEASE_ONLY:
            body['source_window']['next_refresh_in']=_flow_release_in(now)
        if kind=='intraday' and latest.get('errors'):
            body['source_errors']={**body.get('source_errors',{}),**latest['errors']}
            if snapshot:
                this_slot=timestamp(latest['attempt_at']).strftime('%H%M')
                retained=latest.get('slot')!=this_slot or any(api in sources for api in latest['errors'])
                if retained:
                    body['stale']=True
                body['status']='partial'
            reasons=latest['errors']
            body['gaps']=[g for g in body['gaps'] if g.partition('：')[0] not in reasons]
            body['gaps'].extend(f'{api}：{reason}' for api,reason in reasons.items())
        return body

    async def recover_monitor(self,calendar):
        # Latest-only boards frequently still carry the previous exchange date.
        # Reserve 08:35 for that one date, including holidays and weekends. The
        # regular panel route, history fills and trading-hour jobs cannot opt in.
        from .monitor_archive import recovery_target
        now = self.clock()
        day = recovery_target(now, calendar)
        if day is None:
            return None
        return await self.collect('intraday-monitor',day,daily=True,_late_on=now.date().isoformat())

    async def collect(self, name, day, *, daily=False,intraday=False,retry=False,_late_on=None):
        # Jobs with the same intent share a single flight. Daily and historical
        # jobs share a partition lock to merge sources without lost updates.
        key = ('market_snapshot',str(self.store.root),day,name,daily,intraday,retry,_late_on)
        async def work():
            partition = (name,day)
            lock, users = self.locks.get(partition, (asyncio.Lock(), 0))
            self.locks[partition] = (lock,users+1)
            try:
                async with lock:
                    return await self._collect(name,day,daily,intraday,retry,_late_on)
            finally:
                count = self.locks[partition][1]-1
                if count:
                    self.locks[partition] = (lock,count)
                else:
                    self.locks.pop(partition,None)
        return await asyncio.shield(self.flight(key,work))

    async def _collect(self, name, day, daily,intraday=False,retry=False,late_on=None):
        now = self.clock()
        today = now.date().isoformat()
        if day > today or date.fromisoformat(day).weekday() >= 5:
            return {**missing_day(name,day,'非可采集交易日'),'retryable':False}
        late = (late_on == today and day < today and name == 'intraday-monitor' and daily
                and not intraday and '08:35' <= now.strftime('%H:%M') < '09:00')
        if daily and not late and (day != today or now.strftime('%H:%M') < '15:35'):
            return {**missing_day(name,day,'仅在当日 15:35 归档'),'retryable':False}
        if intraday and (day!=today or not (windows.scheduled_slot(name,now) or windows.opening(now)
                                            or (retry and windows.session_minutes(now)))):
            return {**missing_day(name,day,'不在盘中采集窗口'),'retryable':False}
        if name=='auction-review' and day==today and now<auction_release(day):
            return {**missing_day(name,day,'等待09:26竞价结果落盘'),'retryable':True}
        saved = await asyncio.to_thread(self.store.read, name, day,intraday_only=intraday)
        if saved and not empty_auction_unconfirmed(saved.sources,day):
            outstanding = set(saved.body.get('pending_sources', ()))
            outstanding.update(set(saved.body.get('source_errors',{})) & (set(PANEL_SOURCES[name]) - ARCHIVE_ONLY.keys()))
            if name=='auction-review':
                # An opening-only snapshot must still be revisited for the tail boards.
                outstanding.update(api for api in AUCTION_TAIL if api not in saved.sources)
            if day < today:
                # Sources added after this partition was archived are gaps too,
                # even when the old body recorded no error for them.
                outstanding.update(api for api in PANEL_SOURCES[name]
                                   if api not in ARCHIVE_ONLY and api not in saved.sources)
            fresh = day < today or (not daily and (now-timestamp(saved.checked_at)).total_seconds()<TTL)
            if fresh and not outstanding and not intraday and not late:
                return {**saved.body,'retryable':False}
            if daily and saved.body.get('archive_complete'):
                return {**saved.body,'retryable':False}
        try:
            session = await self.session(day)
        except (OSError, SQLAlchemyError):
            session = {}
        if session.get('state') == 'closed':
            return {**missing_day(name,day,'交易日历显示所选日期休市'),'retryable':False}
        if (daily or intraday) and session.get('state') != 'open':
            return {**missing_day(name,day,'当日交易日历待核验'),'retryable':True}
        apis = panel_sources(name,intraday)
        # Tail rankings are not published yet during the morning auction. They are
        # requested only once the close cross has been ranked, so an early snapshot
        # is never reported as a data failure for them.
        morning_phase = name=='auction-review' and day==today and now.strftime('%H:%M') < AUCTION_TAIL_RELEASE
        # Latest-only boards have no historical reconstruction: skip them entirely
        # for prior-day fills so they are never reported as a retryable failure.
        latest_skip = set() if day==today or late else (set(apis) & LATEST_ONLY)
        requested = tuple(api for api in apis if api not in latest_skip
                          and ((daily and not morning_phase) or intraday
                               or (api not in ARCHIVE_ONLY and not (morning_phase and api in AUCTION_TAIL))))
        try:
            local = await self.evidence(day,requested)
        except (OSError, SQLAlchemyError):
            local = {}
        current = dict(saved.sources) if saved else {}
        failures = {}

        # Publish independently verified local data before waiting for optional
        # details such as trading seats. A pending_sources marker survives a restart.
        for api in requested:
            if api not in local:
                continue
            payload,stamp = local[api]
            checked = qualified_source(api,payload,day,stamp)
            if intraday:
                checked=windows.as_of_rows(checked,min(timestamp(stamp),now)) if timestamp(stamp)<=now else None
            if checked is None:
                continue
            old_stamp=current[api][1] if api in current else None
            if old_stamp and name=='auction-review' and opening_receipt(api,old_stamp,day)!=opening_receipt(api,stamp,day):
                replace=opening_receipt(api,stamp,day)
            else:
                replace=not old_stamp or timestamp(stamp)>=timestamp(old_stamp)
            if replace:
                current[api] = (checked,timestamp(stamp).isoformat())

        receipt={}
        sample_meta=None

        def make_body():
            updated = max((timestamp(stamp) for _,stamp in current.values()),default=None)
            result=build_panel(name,day,{a:v[0] for a,v in current.items()},updated.isoformat() if updated else None,intraday=intraday)
            if name=='capital-flow' and result['stock_ranking']['raw_rows']:
                ranking=result['stock_ranking']
                source=ranking['source_api']
                measured=receipt.get(source,{})
                if sample_meta:
                    ranking.update(sample_meta)
                elif measured.get('verified'):
                    ranking['capture']='gateway'
                    ranking['batch_complete']=measured['raw_rows']==ranking['raw_rows']
                    ranking['raw_rows']=measured['raw_rows']
                    ranking['complete']=ranking['batch_complete'] and not ranking['conflict_codes']
                elif saved and source in saved.sources and current.get(source)==saved.sources[source]:
                    previous=saved.body.get('stock_ranking',{})
                    for field in ('complete','batch_complete','capture','reported_total','source_order_prefix'):
                        if field in previous:
                            ranking[field]=previous[field]
            if name=='intraday-monitor':
                from .monitor_archive import describe_radar
                result.update(describe_radar(day,current))
            if name=='auction-review':
                # Fetched-at belongs to the receipt. Only early receipts prove observation at the open.
                early=[timestamp(stamp) for api,(_,stamp) in current.items() if opening_receipt(api,stamp,day)]
                result['auction_captured_at']=max(early).isoformat() if early else None
            return result

        pending = [api for api in requested if api not in current]
        if not daily and not intraday and not saved and current and pending:
            interim = make_body()
            core_rows = ('items','sectors','grabs','limit_up','broken','strong')
            if any(interim.get(field) for field in core_rows):
                interim.update(status='partial',pending_sources=pending,
                               reason='已载入该日核验数据，其余明细正在后台补齐')
                entry = Snapshot(now.isoformat(),interim,current.copy())
                await asyncio.to_thread(self.store.write,name,day,entry)

        old=windows.read_latest(self.store.root,day).get(name,{}) if intraday else {}
        attempted=dict(old.get('remote_attempted_at',{}))
        outcomes=dict(old.get('last_source_outcomes',{}))
        plan=None
        budget=None
        if intraday and windows.opening(now) and self.opening_budget:
            budget=await asyncio.to_thread(self.opening_budget,now)
            plan=windows.choose_opening(name,now,current,attempted,budget)
        async def resolve(api):
            if api in current:
                # A verified period=0 auction remains the same after the opening bell.
                if name=='auction-review':
                    return
                stamp = timestamp(current[api][1])
                if (day < today and not late) or (daily and stamp.strftime('%Y-%m-%d %H:%M') >= day+' 15:35'):
                    receipt[api]=dict(source='local',at=stamp.isoformat(),remote_calls=0)
                    return
                usable=(windows.reusable_source(name,now,stamp) if intraday else (now-stamp).total_seconds()<TTL)
                if not daily and usable:
                    receipt[api]=dict(source='local',at=stamp.isoformat(),remote_calls=0)
                    return
            if plan is not None and api not in plan:
                receipt[api]=dict(source='deferred',at=now.isoformat(),code='opening_reserved',remote_calls=0)
                last=outcomes.get(api,{})
                failures[api]=last.get('reason') or '开盘额度留给全市场与当前行情，随后重试'
                return
            # The wire request has no date parameter. Always validate against
            # the target trading day below, never against the receipt date.
            params = source_params(api,today if late else day,today)
            if params is None:
                return
            started=time.monotonic()
            with observe_panel_request() as trace:
                try:
                    async with asyncio.timeout(32):
                        token=intraday_panel.set(intraday)
                        try:
                            result = await (self.background_request if intraday else self.request)(api,params)
                        finally:
                            intraday_panel.reset(token)
                except (OSError, TimeoutError) as exc:
                    now_at=self.clock().isoformat()
                    reason='量脉采集超过等待时限' if isinstance(exc,TimeoutError) else '量脉连接失败'
                    failures[api]=reason
                    receipt[api]=dict(source='gateway',at=now_at,code='timeout' if isinstance(exc,TimeoutError) else 'transport_error',
                                      transport=type(exc).__name__,elapsed_ms=round((time.monotonic()-started)*1000),
                                      reason=reason,**trace)
                    if trace['remote_calls']:
                        attempted[api]=now_at
                    return
            meta=result.get('_meta',{})
            receipt[api]=dict(source='gateway',at=self.clock().isoformat(),code=result.get('code'),
                              stage=trace['stage'],http_started_at=trace['http_started_at'],
                              remote_calls=meta.get('remoteCalls',trace['remote_calls']),budget_scope=meta.get('budgetScope'),
                              transport=meta.get('transport'),elapsed_ms=round((time.monotonic()-started)*1000),retry_after=meta.get('retryAfterSeconds'))
            if meta.get('remoteCalls') or result.get('ok'):
                attempted[api]=self.clock().isoformat()
            if not result.get('ok'):
                code = str(result.get('code','unavailable'))
                failures[api] = '量脉请求失败 ('+code+')' if len(code)<=32 and code.replace('_','').isalnum() else '量脉请求失败'
                return
            stamp = result.get('_meta',{}).get('fetchedAt') or self.clock()
            data=result.get('data')
            from app.liangmai.parsing import records,source_date
            raw=records(data)
            if api=='anomaly_emotion_cycle' and isinstance(data,dict) and isinstance(data.get('colNameList'),list):
                columns=data['colNameList']
                raw=[dict(zip(columns,row)) for row in data.get('contentList',[]) if isinstance(row,list) and len(row)==len(columns)]
            receipt[api]['raw_rows']=len(raw)
            dated={d for row in raw for key in ('t','trade_date','tradeDate','date','date1','time')
                   if (d:=source_date(row.get(key)))}
            receipt[api]['source_dates']=sorted(dated)
            receipt[api]['latest_source_day']=max(dated,default=None)
            checked = qualified_source(api,data,day,stamp)
            if name=='intraday-monitor' and timestamp(stamp)>self.clock():
                checked=None
            if intraday:
                observed=self.clock()
                checked=windows.as_of_rows(checked,min(timestamp(stamp),observed)) if timestamp(stamp)<=observed else None
            if checked is None:
                if dated and day not in dated:
                    failures[api]=f'上游返回 {len(raw)} 行，最新日期为 {max(dated)}，缺少 {day}'
                else:
                    failures[api]='未取得该交易日可核验的记录'
                receipt[api]['verified']=False
                receipt[api]['reason']=failures[api]
            else:
                receipt[api]['verified']=True
                receipt[api]['verified_rows']=len(checked) if isinstance(checked,list) else None
                current[api] = (checked,timestamp(stamp).isoformat())

        await asyncio.gather(*(resolve(api) for api in requested))
        # A capped audit receipt covers the head of the upstream rate list only.
        # Keep a complete stock partition even when a newer bounded sample exists.
        if intraday and name=='capital-flow' and self.audit_sample and CAPITAL_RATE not in current:
            sample=await asyncio.to_thread(self.audit_sample,CAPITAL_RATE,{},day)
            if sample and sample.get('truncated') and sample.get('fetched_at'):
                observed=timestamp(sample['fetched_at'])
                checked=qualified_source(CAPITAL_RATE,sample.get('rows'),day,observed)
                known=windows.as_of_rows(checked,observed) if observed<=self.clock() else None
                if known:
                    current[CAPITAL_RATE]=(known,observed.isoformat())
                    sample_meta=dict(capture='official_audit_sample',complete=False,reported_total=sample.get('total_rows'),
                                     source_order_prefix=len(known))
                    receipt.setdefault(CAPITAL_RATE,{})['local_sample']=dict(at=observed.isoformat(),rows=len(known))
        if empty_auction_unconfirmed(current,day):
            current.pop('auction_one_word_limit')
            failures['auction_one_word_limit'] = '零值空表缺少同日竞价记录佐证'
        body = make_body()
        if name=='capital-flow' and body['stock_ranking'].get('capture')=='official_audit_sample':
            n=body['stock_ranking']['source_order_prefix']
            body['status']='partial'
            body['gaps'].append(f'{CAPITAL_RATE}：仅保留了当日净流入率榜前 {n} 行，完整分区待采')
        if name == 'lhb-daily' and not body['items'] and not body['branches']:
            body.update(status='missing',reason='该日尚无可核验的上榜个股或营业部统计')
        if failures:
            body['source_errors'] = failures
            stale = [api for api in failures if api in current]
            if stale:
                body['stale'] = True
                body['status'] = 'partial'
                body['gaps'].extend(f'{api}：刷新失败，沿用该日已核验快照' for api in stale)
        if day < today and body['status'] != 'missing':
            body = history_view(name,day,body,current)
        if daily:
            body['archive_complete'] = not failures and body['status'] != 'missing'
        elif saved and saved.body.get('archive_complete'):
            body['archive_complete'] = True
        if intraday:
            slot=now.strftime('%H%M')
            stamps={api:windows.source_time(api,values,timestamp(stamp),day) for api,(values,stamp) in current.items()}
            valid=[at for api,(at,_) in stamps.items() if api not in failures or (api==CAPITAL_RATE and sample_meta)]
            body['snapshot_kind']='intraday'
            body['source_times']={api:dict(at=at.isoformat(),basis=basis) for api,(at,basis) in stamps.items()}
            outcomes.update({api:item for api,item in receipt.items() if item.get('source')=='gateway' and item.get('remote_calls')})
            state=dict(attempt_at=now.isoformat(),finished_at=self.clock().isoformat(),errors=failures,status=body['status'],
                       source_receipts=receipt,opening_budget=budget,remote_attempted_at=attempted,last_source_outcomes=outcomes,
                       retry_sources=[api for api,r in receipt.items()
                                      if r.get('source')=='deferred' or str(r.get('code')) in windows.RETRY_CODES])
            if valid:
                source_at=max(valid).isoformat()
                body['source_at']=source_at
                state.update(slot=slot,at=source_at,age_seconds=max(0,int((self.clock()-max(valid)).total_seconds())))
                entry=Snapshot(self.clock().isoformat(),body,current)
                await asyncio.to_thread(self.store.write,name,day,entry,kind='intraday',slot=slot)
            await asyncio.to_thread(windows.update_latest,self.store.root,day,name,state)
            if valid and name == 'mood-snapshot' and self.pool_publisher:
                try:
                    published = await self.pool_publisher(day, entry, state)
                    if published:
                        log.info('Market pool receipts %s', published)
                except (ValueError, TypeError, SQLAlchemyError, OSError, TimeoutError) as exc:
                    # The durable panel remains usable; direct collection is independent.
                    log.warning('Market pool receipt publication failed %s %s', day, type(exc).__name__)
        elif body['status'] != 'missing':
            # A failed close cannot promote an untouched intraday file to a closing snapshot.
            verified_close=any(timestamp(stamp).strftime('%Y-%m-%d %H:%M')>=day+' 15:35'
                               for api,(_,stamp) in current.items() if api not in failures)
            # A retry that produced no new radar receipt must not replace a
            # previously preserved partial board, nor promote an intraday file.
            radar_updated = name!='intraday-monitor' or current != (saved.sources if saved else {})
            if (not daily or verified_close) and radar_updated:
                entry = Snapshot(self.clock().isoformat(),body,current)
                await asyncio.to_thread(self.store.write,name,day,entry,kind='eod' if daily else None)
        return {**body, 'retryable':bool(failures)}


_service = MarketSnapshots(pool_publisher=publish_pools)
archive_store = _service.store
get_panel = _service.get
collect_panel = _service.collect
recover_monitor = _service.recover_monitor


def panel_retry_ready(name, entry, at):
    """Veto a between-slot retry while the provider cooldown or shared circuit is still binding."""
    from app.liangmai.client import liangmai
    receipts = entry.get('source_receipts', {})
    apis = panel_sources(name, True)
    for api in entry.get('retry_sources', ()):
        if api not in apis:
            continue
        item = receipts.get(api, {})
        if item.get('source') == 'deferred':
            continue
        until = item.get('retry_after')
        if until:
            try:
                finished = datetime.fromisoformat(entry.get('finished_at') or entry['attempt_at'])
            except (KeyError, ValueError):
                finished = at
            if finished + timedelta(seconds=float(until)) > at:
                return False
        if api in {'market_snapshot_all', 'market_quote_all'} and liangmai.snapshot_eligible_at(api) > time.monotonic():
            return False
    return True


async def prepare_coverage():
    """Warm source coverage from existing archives before accepting any HTTP traffic."""
    def scan():
        for name in PANEL_SOURCES:
            _service.store.coverage(name)
    await asyncio.to_thread(scan)


def _flow_release_in(now):
    release = datetime.fromisoformat(f"{now.date()}T{RELEASE_TIMES['capital-flow']}").replace(tzinfo=SH)
    return max(0, int((release-now).total_seconds()))


async def intraday_status(day=None):
    from app.liangmai.client import liangmai
    from app.services.market_session import stored_calendar,session_state
    from app.youzi.fund_collector import latest_report
    now=_service.clock()
    day=day or now.date().isoformat()
    latest=await asyncio.to_thread(windows.read_latest,_service.store.root,day)
    monitored={name:tuple(dict.fromkeys((*PANEL_SOURCES[name], *panel_sources(name,True)))) for name in windows.INTERVALS}
    def counts():
        return liangmai._attempt_budget.panel_counts(day,tuple(api for apis in monitored.values() for api in apis))
    totals=await asyncio.to_thread(counts)
    try:
        calendar=session_state(day,await stored_calendar())['state']
    except (OSError,SQLAlchemyError):
        calendar='unknown'
    panels={}
    for name,interval in windows.INTERVALS.items():
        entry=latest.get(name,{})
        detail=windows.window('intraday',entry.get('at'),now,name,day,retry=bool(entry.get('retry_sources')))
        if name=='capital-flow' and name in RELEASE_ONLY and day==now.date().isoformat():
            detail['next_refresh_in']=_flow_release_in(now) or None
        panels[name]=dict(latest_at=detail['at'],age_seconds=detail['age_seconds'],interval=interval,
            next_in=detail['next_refresh_in'] if calendar=='open' else None,last_attempt_at=entry.get('attempt_at'),opening_budget=entry.get('opening_budget'),
            source_receipts=entry.get('source_receipts',{}),last_source_outcomes=entry.get('last_source_outcomes',{}),retry_sources=entry.get('retry_sources',[]),
            status=entry.get('status','pending'),errors=entry.get('errors',{}),
            upstream_calls=sum(totals.get(api,0) for api in monitored[name]),
            by_api={api:totals.get(api,0) for api in monitored[name]})
    return dict(day=day,at=now.isoformat(),trade_session=calendar,panels=panels,
                candidate_funds=await asyncio.to_thread(latest_report, day, now),
                calls_basis='当日共享网关实际 HTTP 启动数（按接口，含其他调用方）')
