"""Resolve charts from local price history. Only a missing five-session chart may pull prices."""
import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import logging
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from app.liangmai.bucket import PrioritySlots, foreground_chart
from app.liangmai.client import liangmai
from app.services.data_evidence import SH
from .period_store import PeriodStore

CALENDAR = {'day', 'week', 'month', 'year'}
NEGATIVE_TTL = 30
log = logging.getLogger(__name__)


_panel_trace=ContextVar('panel_gateway_attempt',default=None)


@contextmanager
def observe_panel_request():
    # Each concurrent source gets its own trace. Only the shared gateway's
    # on_attempt callback proves that this particular HTTP call was started.
    trace=dict(stage='unobserved',remote_calls=None,http_started_at=[])
    token=_panel_trace.set(trace)
    try:
        yield trace
    finally:
        _panel_trace.reset(token)


class HistoryQueued(Exception):
    pass


def count_bars(body):
    if body.get('interval') == 240 and body.get('forming'):
        return len(body.get('items', ())) + 1
    return sum(len(s['items']) for s in body.get('days', ())) or len(body.get('items', ()))


def deliver(body, day, now, *, hit=True, stale=False, source='local', stamp=None):
    gaps = body['gaps']
    if body['status'] == 'partial' and not gaps['count']:
        raise ValueError('部分行情缺少可定位的缺口')
    info = body.get('cache', {})
    stamp = stamp or info.get('refreshed_at') or body.get('fetched_at') or now.isoformat()
    if isinstance(stamp, datetime):
        stamp = stamp.isoformat()
    age = max(0, int((now - datetime.fromisoformat(stamp)).total_seconds()))
    hit = hit and (count_bars(body) > 0 or body['status'] == 'closed')
    return {**body, 'cache': dict(hit=hit, source=source, age_seconds=age,
            stale=stale or bool(info.get('stale')), refreshed_at=stamp, bars=count_bars(body),
            missing_days=gaps['missing_days'])}


class PeriodCache:
    def __init__(self, store=None, gateway=None, clock=None):
        self.store = store if store is not None else PeriodStore()
        self.gateway = gateway if gateway is not None else liangmai
        self.use_datahub = gateway is None
        self.clock = clock or (lambda: datetime.now(SH))
        self.slots = PrioritySlots(2)
        self.tasks = {}
        self.slow_reads = set()
        self.five_frames = OrderedDict()
        self.failures = OrderedDict()
        self.recent_keys = OrderedDict()
        self.hits = self.misses = self.joined = self.upstream_calls = 0
        self.partial_responses = self.warming_responses = 0
        self.miss_ms = 0.0
        self.last_warning = float('-inf')

    def singleflight(self, key, load):
        """All chart and daily snapshot readers of one partition share one pending task."""
        task = self.tasks.get(key)
        if task is not None:
            if key[0] != 'market_snapshot':
                self.joined += 1
            return task

        async def run():
            try:
                return await load()
            finally:
                self.tasks.pop(key, None)

        task = asyncio.create_task(run())
        self.tasks[key] = task
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return task

    async def _request(self, api, params, timeout, interactive, *, chart=True):
        trace=None if chart else _panel_trace.get()
        if trace is not None:
            trace.update(stage='waiting_panel_slot',remote_calls=0)
        def attempted():
            if trace is not None:
                trace.update(stage='http_started',remote_calls=trace['remote_calls']+1)
                trace['http_started_at'].append(datetime.now(SH).isoformat())
            if chart:
                self.upstream_calls += 1
        async with self.slots.take(interactive):
            if trace is not None:
                trace['stage']='waiting_gateway'
            token = foreground_chart.set(interactive)
            try:
                return await self.gateway.chart_request(api, params, timeout=timeout or 8, on_attempt=attempted)
            finally:
                foreground_chart.reset(token)

    def _error(self, key, reason):
        prior = self.failures.get(key, {})
        self.failures[key] = dict(reason=reason, at=self.clock().isoformat(),
                                  attempts=prior.get('attempts', 0)+1, until=monotonic()+NEGATIVE_TTL)
        self.failures.move_to_end(key)
        if len(self.failures) > 512:
            self.failures.popitem(last=False)

    async def _backfill(self, key, saved, interactive):
        from .local_minutes import backfill_five
        code, day, period, adjust = key
        failure = None
        attempted = False

        async def upstream(api, params, ttl=0, timeout=None):
            nonlocal failure, attempted
            if self.use_datahub:
                # Normal page reads have already returned. Only the durable worker
                # may contact the historical vendor and publish missing native bars.
                from app.datahub.service import get
                through = datetime.strptime(params['et'][:8],'%Y%m%d').date().isoformat()
                hub = await get(api,day=through,**params)
                if hub['status'] not in ('ready','partial') or not hub.get('data'):
                    raise HistoryQueued(hub.get('reason') or '五日分钟缺口已登记，等待本地归档')
                return dict(ok=True,data=hub['data'])
            attempted = True
            if api=='kline_vip_history' and params.get('interval')=='1' and 'lt' not in params:
                from app.liangmai.minute_windows import fetch_window
                async def chunk(name,wire,ttl):
                    return await self._request(name,wire,timeout,interactive)
                result=await fetch_window(params,chunk)
            else:
                result = await self._request(api, params, timeout, interactive)
            if not result.get('ok'):
                # Only return protocol status codes. Provider messages can contain credentials.
                status = str(result.get('code', 'unavailable'))
                safe = status if status.isascii() and status.replace('_', '').isalnum() and len(status)<32 else 'unavailable'
                failure = '量脉请求失败 (' + safe + ')'
                raise RuntimeError(failure)
            return result

        try:
            async with asyncio.timeout(22):
                body = await backfill_five(code, day, self.clock(), upstream,
                    cached_body=saved[0] if saved else None)
                if not count_bars(body):
                    self._error(key, '请求区间未取得有效分钟行情')
                    return None
                stamp = self.clock().isoformat()
                await asyncio.to_thread(self.store.write, code, period, day, body,
                    source='upstream' if attempted else 'local', source_api=(body.get('days') or [{}])[-1].get('source') or 'kline_vip_history',
                    through_day=body.get('through_day'), missing_days=body['gaps']['missing_days'],
                    fetched_at=stamp, warehouse_checked=True)
                self.failures.pop(key, None)
                return deliver(body, day, self.clock(), hit=not attempted,
                               source='upstream' if attempted else 'local', stamp=stamp)
        except HistoryQueued as exc:
            self._error(key,str(exc))
            return None
        except Exception as exc:
            reason = '五日补库未完成 ('+type(exc).__name__+')'
            if isinstance(exc, TimeoutError):
                reason = '五日补库超时'
            elif str(exc) == '量脉未返回缺口交易日的有效行情':
                reason = '量脉未返回缺口交易日的有效行情'
            self._error(key, failure or reason)
            return None

    def _remember_five(self, key, body):
        if count_bars(body):
            self.five_frames[key] = body
            self.five_frames.move_to_end(key)
            if len(self.five_frames)>24:
                self.five_frames.popitem(last=False)
        return body

    async def five(self, key, now, local_only, prefetch):
        from .local_minutes import local_five
        code, day, period, adjust = key
        def first_frame(body):
            self._remember_five(key,deliver(body,day,now))
        local = await local_five(code, day, now, on_partition=first_frame)
        if not local['gaps']['count']:
            return deliver(local, day, now)
        saved = await asyncio.to_thread(self.store.read, code, period, day)
        if saved and saved[0].get('adjustment', 'n') not in ('n', '不复权'):
            saved = None
        previous = deliver(local, day, now, hit=False, stale=True)
        if saved:
            cached, meta = saved
            if (cached.get('code')==code and cached.get('day')==day and count_bars(cached)
                    and cached.get('gaps') and (cached.get('through_day') or day)<=day
                    and (not count_bars(local) or (cached.get('through_day') or '')>(local.get('through_day') or ''))):
                # A validated historical render partition can serve the first frame
                # while its original native rows are being promoted to chart_bars.
                actual = [s['day'] for s in cached['days'] if s['items']]
                earliest = min(actual)
                target = local.get('requested_days')
                if target and not any(d in target for d in actual):
                    from .local_minutes import _five_reference
                    cached = _five_reference(local, {**cached, 'available_from':earliest,
                        'through_day':max(actual), 'anchor_close':cached.get('anchor_close')})
                previous = deliver({**cached,'available_from':earliest},day,now,
                                   stamp=meta['fetched_at'],stale=day==now.date().isoformat())
            checked = meta.get('warehouse_checked', False)
            age = (now - datetime.fromisoformat(meta['fetched_at'])).total_seconds()
            verified_gaps = cached.get('gaps', {})
            current_gaps = local['gaps']
            warehouse_intact = (set(current_gaps['missing_times']) <= set(verified_gaps.get('missing_times', ()))
                                and set(current_gaps['missing_days']) <= set(verified_gaps.get('missing_days', ())))
            if checked and warehouse_intact and (day < now.date().isoformat() or age <= 15):
                # Re-check the actual warehouse on every visit; a verified gap stays explicit.
                if not count_bars(local) and count_bars(previous):
                    return previous
                return deliver(local, day, now, stamp=meta['fetched_at'])
        if local_only:
            if not count_bars(previous):
                previous.update(available_from=None,reason='本地尚无该股票截至所选日期的可展示分时数据')
            return previous
        waiting = self.failures.get(key)
        if key in self.tasks or not waiting or waiting['until'] <= monotonic():
            self.singleflight(key, lambda: self._backfill(key, saved, not prefetch))
        # The very first reader receives whatever exists locally, including precise
        # gaps. Never join the vendor/worker future on the HTTP request path.
        waiting = self.failures.get(key)
        if count_bars(previous):
            return {**previous, 'status':'partial' if previous['gaps']['count'] else 'ready', 'retry_after':2}
        reason = '本地尚无该股票截至所选日期的可展示分时数据'
        return {**previous, 'status':'missing', 'available_from':None, 'retry_after':2,
                'cache':{**previous['cache'], 'hit':False}, 'reason':reason,
                'note':reason+'；'+(waiting['reason'] if waiting else '已登记分钟补数')}

    async def resolve(self, code, anchor_day, period, adjust, *, view='latest', local_only=False, prefetch=False):
        if local_only:
            return await self._resolve(code, anchor_day, period, adjust, view, True, prefetch)
        # The deadline also covers local I/O (a busy disk or an unavailable database).
        # Finishing a timed-out five-day request still publishes directly to the warehouse.
        started = monotonic()
        work = asyncio.create_task(self._resolve(code, anchor_day, period, adjust, view, False, prefetch))
        try:
            done, _ = await asyncio.wait({work}, timeout=.76)
            if done:
                return self._observe(work.result(), started, prefetch)
        except (OSError, SQLAlchemyError):
            log.warning('本地行情读取暂不可用 %s/%s/%s', code, anchor_day, period)
        finally:
            if not work.done():
                self.slow_reads.add(work)
                work.add_done_callback(self._read_finished)
        if period=='five':
            frame = self.five_frames.get((code,anchor_day,period,adjust))
            if frame:
                return self._observe({**frame, 'retry_after':2,
                    'cache':{**frame['cache'],'stale':True}}, started, prefetch)
        empty = {'days':[]} if period in ('trend','five') else {'items':[]}
        warming = dict(**empty, code=code, day=anchor_day, status='warming', retry_after=2,
                    adjustment='前复权' if adjust=='f' else 'n',
                    gaps=dict(missing_days=[],missing_times=[],count=0),
                    cache=dict(hit=False,source='local',age_seconds=0,stale=True,refreshed_at=None,
                               bars=0,missing_days=[]), note='正在核对本地行情')
        if period=='five':
            warming.update(available_from=None, reason='本地五日分时仍在读取')
        return self._observe(warming, started, prefetch)

    def _read_finished(self, task):
        self.slow_reads.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error:
                log.warning('后台行情读取失败 (%s)', type(error).__name__)

    async def _resolve(self, code, anchor_day, period, adjust, view, local_only, prefetch):
        now = self.clock()
        key = (code, anchor_day, period, adjust)
        self.recent_keys[key] = None
        self.recent_keys.move_to_end(key)
        if len(self.recent_keys) > 128:
            self.recent_keys.popitem(last=False)
        if period == 'trend':
            from .local_trend import local_trend
            result = await local_trend(code, anchor_day)
            if (self.use_datahub and not local_only and not prefetch and result['requested_session']=='open'
                    and result['gaps']['count'] and anchor_day < now.date().isoformat()):
                from .collector import queue_chart_gap
                # The shared scheduler owns all wire calls. The read only leases
                # the requested stock/date, never the displayed prior session.
                repair = await queue_chart_gap(code,anchor_day)
                result = dict(result,minute_repair=repair,history_pending=repair['state']=='queued')
                if result['history_pending']:
                    result['retry_after']=3
        elif period == 'five':
            group=('local-five-read',*key,local_only,prefetch)
            result = await asyncio.shield(self.singleflight(group,lambda:self.five(key, now, local_only, prefetch)))
            self._remember_five(key,result)
        else:
            from app.services.period_sources import resolve
            # Calendar views can have different cutoffs for the same requested anchor.
            group=('built-period',*key,view if period in CALENDAR else 'n',local_only or prefetch)
            result=await asyncio.shield(self.singleflight(group,lambda:resolve(
                code,anchor_day,period,view,now,enqueue=self.use_datahub and not local_only and not prefetch)))
        return result

    def _observe(self, result, started, prefetch):
        if not prefetch:
            self.partial_responses += int(result['status'] == 'partial')
            self.warming_responses += int(result['status'] == 'warming')
            if result['cache']['hit']:
                self.hits += 1
            else:
                self.misses += 1
                self.miss_ms += (monotonic()-started)*1000
                total = self.hits + self.misses
                if self.hits < .9*total and monotonic()-self.last_warning >= 60:
                    log.warning('行情本地命中率 %.1f%% (%d/%d)', self.hits*100/total, self.hits, total)
                    self.last_warning = monotonic()
        return result

    def status(self):
        total = self.hits + self.misses
        return dict(hits=self.hits, misses=self.misses, entries=self.store.entries(), evictions=0,
                    hit_rate=round(self.hits/total, 4) if total else None,
                    low_hit_rate=self.hits < .9*total,
                    avg_miss_ms=round(self.miss_ms/self.misses, 2) if self.misses else None,
                    upstream_calls=self.upstream_calls, joined=self.joined, inflight=sum(k[0] != 'market_snapshot' for k in self.tasks),
                    partial_responses=self.partial_responses, warming_responses=self.warming_responses,
                    key_fields=['code','anchor_day','period','adjust'], recent_keys=list(self.recent_keys), last_errors=[dict(key=k, reason=v['reason'],
                        at=v['at'], attempts=v['attempts']) for k,v in self.failures.items()])

    async def close(self):
        tasks = [*self.tasks.values(), *self.slow_reads]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def prepare_local_charts():
    # Load decoders and the local trading calendar before accepting the first chart request.
    from . import local_daily, local_trend
    from .local_minutes import local_calendar
    await local_calendar()


_service = PeriodCache()
resolve_period = _service.resolve
cache_status = _service.status
close_cache = _service.close


async def request_background_source(api,params):
    return await _service._request(api,params,18,False,chart=False)


async def request_snapshot_source(api, params):
    return await _service._request(api, params, 18, True, chart=False)


def record_minute_attempt():
    """Called by the shared backfill worker when an actual 1m vendor request starts."""
    _service.upstream_calls += 1


snapshot_flight = _service.singleflight
