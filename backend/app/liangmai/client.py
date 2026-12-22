"""Async gateway client: versioned contracts, bounded retries and shared requests."""
import asyncio
from collections import Counter, OrderedDict, deque
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import time
import os
import sqlite3
from pathlib import Path
import re

import httpx
from app.config import get_settings
from app.liangmai.contracts import prepare, unpack, CATALOG
from app.liangmai.attempt_budget import AttemptBudget, SNAPSHOTS, intraday_panel, watched_chart
from app.liangmai.sampling_window import (
    ALTERNATE, PRIMARY, SamplingWindow, SnapshotPreference, protect_market_wire, safe_transport_code, trace_wire,
)
from app.liangmai.snapshot_circuit import SnapshotCircuit, market_sample, RECOVERY_CODES
from app.services.data_evidence import SH
from app.liangmai.bucket import GatewaySlots, TokenBucket, foreground_chart, history_lane, history_rate, daily_history_active


class LiangmaiClient:
    def __init__(self, config=None):
        self.settings = config or get_settings()
        self.gateway = self.settings.liangmai_gateway.rstrip('/')
        self._http = None
        self._cache = OrderedDict()
        self._inflight = {}
        self._minute_waiters = {}
        # The deployed gateway, research queries and APS producer use this same budget.
        shared = Path(os.environ.get('GUANMAI_STATE', Path.home()/'.local/share/guanmai/postgres'))/'gateway_budget.sqlite3'
        self._wire_slots = GatewaySlots(shared.with_name("gateway_slots") if config is None else None)
        self._bucket = TokenBucket(shared if config is None else None)
        self._attempt_budget = AttemptBudget(shared if config is None else None,
                                             peak_rate=self.settings.liangmai_peak_rate,
                                             safe_rate=self.settings.liangmai_safe_rate)
        self.snapshot_circuit = SnapshotCircuit(shared.with_name('snapshot_circuit.json') if config is None else None)
        self._pause_until = 0.0
        self._snapshots = {}
        self._deadline = ContextVar("liangmai_transport_deadline", default=None)
        self._round_timer = ContextVar("snapshot_round_timer", default=None)
        self._round_trace = ContextVar("snapshot_transport_errors", default=None)
        self.last_snapshot_round = None
        self._preference = SnapshotPreference()
        self._record_wire = config is None
        self._recent = deque(maxlen=30)
        self._stats = dict(remoteCalls=0, cacheHits=0, coalesced=0, errors=0)

    async def connect(self):
        if self._http is None or self._http.is_closed:
            # Query authentication is required by the new official MCP client.
            # Disable httpx INFO request logs: they otherwise include the token URL.
            import logging
            logging.getLogger('httpx').setLevel(logging.WARNING)
            self._http = httpx.AsyncClient(timeout=self.settings.liangmai_timeout,
                limits=httpx.Limits(max_connections=10), trust_env=False, follow_redirects=False)

    async def close(self):
        tasks = list(self._inflight.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._http:
            await self._http.aclose()
        self._cache.clear()

    def _error(self, api, code, msg, **meta):
        return {'ok': False, 'code': code, 'msg': msg, 'data': None,
                '_meta': {'api': api, 'source': 'liangmai', 'cacheHit': False,
                          'dataMissing': True, **meta}}

    async def call(self, api: str, params: dict = None, ttl: int = 0, timeout: float | None = None, *, deadline=None) -> dict:
        # deadline: optional transport-start guard (callable -> aware datetime).
        # Checked before EVERY physical batch/request, never only at round start.
        token = self._deadline.set(deadline)
        try:
            return await self._call_inner(api, params, ttl, timeout)
        finally:
            self._deadline.reset(token)

    async def _call_inner(self, api: str, params: dict = None, ttl: int = 0, timeout: float | None = None) -> dict:
        try:
            name, p = prepare(api, params)
        except (ValueError, TypeError) as exc:
            return self._error(api, 'invalid_request', str(exc), remoteCalls=0)
        # The full-market response routinely takes more than the single-stock budget.
        # All callers use this same key, cache and cooldown, including the account.
        if name in SNAPSHOTS:
            limit = 55 if name == "market_snapshot_all" else 45
            timeout = limit if timeout is None else min(timeout,limit)
        # Canonical keys let old and new names share one request/cache entry.
        key = json.dumps([name, p, timeout], sort_keys=True, separators=(',', ':'))
        # A scheduled auction batch cannot share a task that may start after
        # its cutoff. An ordinary concurrent call must not clear that cutoff.
        if isinstance(guard := self._deadline.get(), SamplingWindow):
            # Never create a second in-flight poll because microseconds differ.
            key += '|continuous'
        elif guard is not None:
            key += '|' + guard().isoformat()
        now = time.monotonic()
        if ttl > 0 and key in self._cache:
            created, stored_ttl, result = self._cache[key]
            if now - created < min(ttl, stored_ttl):
                self._stats['cacheHits'] += 1
                self._cache.move_to_end(key)
                out = deepcopy(result)
                out['_meta'].update(cacheHit=True, cacheAgeSeconds=round(now-created, 3), remoteCalls=0)
                if name in SNAPSHOTS and self.snapshot_circuit.status()['failures']:
                    out['_meta']['stale'] = True
                return out
            del self._cache[key]
        shared = key in self._inflight
        if not shared:
            task = asyncio.create_task(self._bounded(name, p, ttl, key, timeout))
            self._inflight[key] = task
        else:
            self._stats['coalesced'] += 1
        out = deepcopy(await asyncio.shield(self._inflight[key]))
        if shared:
            out['_meta'].update(coalesced=True, remoteCalls=0)
        return out

    async def _bounded(self, api, params, ttl, key, timeout=None):
        started = time.monotonic()
        snapshot = api in SNAPSHOTS
        attempted_at = None
        first_attempt = None
        trace = {}
        scheduled = isinstance(self._deadline.get(),SamplingWindow)
        sent = 0
        def mark_attempt():
            nonlocal attempted_at, first_attempt, sent
            sent += 1
            attempted_at = datetime.now(timezone.utc).isoformat()
            if first_attempt is None:
                trace['queueMs'] = round((time.monotonic()-started)*1000)
            first_attempt = first_attempt or attempted_at
            if self._record_wire and scheduled:
                try:
                    trace_wire(attempted_at,first_attempt,trace.get('sourceApi'))
                except OSError:
                    import logging
                    logging.getLogger(__name__).warning('行情发送时序未能写入')
        try:
            try:
                budget = self.settings.liangmai_total_timeout if timeout is None else min(110, max(self.settings.liangmai_total_timeout, timeout+5))
                if api == "market_snapshot_all":
                    budget += 50  # Leave room for one serial standby response after the primary timeout.
                if snapshot:
                    guard = self._deadline.get()
                    if isinstance(guard, SamplingWindow):
                        budget = min(budget, max(0., (guard.finish_by - datetime.now(SH)).total_seconds()))
                    timer = asyncio.timeout(budget)
                    token = self._round_timer.set(timer)
                    trace_token = self._round_trace.set(trace)
                    try:
                        async with timer:
                            result = await self._execute(api, params, timeout, mark_attempt)
                    finally:
                        self._round_timer.reset(token)
                        self._round_trace.reset(trace_token)
                else:
                    result = await asyncio.wait_for(self._execute(api, params, timeout), budget)
            except asyncio.TimeoutError:
                result = self._error(api, 'deadline_exceeded', '数据请求超出总时间预算')
            if snapshot:
                # Set immediately before HTTP I/O, after the shared rate limiter.
                # A deadline while waiting for a slot must not look like an upstream outage.
                result['_meta']['providerAttemptedAt'] = attempted_at
                result['_meta']['roundStartedAt'] = first_attempt
                result['_meta']['remoteCalls'] = sent
                # The trace names the last standby target; a successful in-round
                # retry back on the first transport is the true receipt source.
                receipt_source = result['_meta'].get('sourceApi')
                result['_meta'].update(trace)
                if result['ok'] and receipt_source:
                    trace['sourceApi'] = result['_meta']['sourceApi'] = receipt_source
                if sent:
                    # Store safe transport timestamps separately from exchange
                    # time. A standby receipt alone cannot date its primary.
                    self.last_snapshot_round = dict(
                        api=api, first_api=trace.get('firstApi',api),
                        source_api=trace.get('sourceApi',api), queue_ms=trace.get('queueMs'),
                        fresh_codes=result['_meta'].get('freshCodes'),
                        watermark=result['_meta'].get('sampleWatermark'),
                        started_at=first_attempt, standby_at=attempted_at if sent>1 else None,
                        finished_at=datetime.now(SH).isoformat(), transports=sent,
                        http=trace.get('http',[]),
                        elapsed_ms=round((time.monotonic()-started)*1000),
                        primary_error=safe_transport_code(result['_meta'].get('primaryError')),
                        standby_skipped=safe_transport_code(result['_meta'].get('standbySkipped')),
                        error=None if result['ok'] else safe_transport_code(result['code']))
                    result['_meta']['snapshotRound'] = self.last_snapshot_round
            result['_meta']['elapsedMs'] = round((time.monotonic()-started)*1000)
            self._recent.append({k: result['_meta'].get(k) for k in ('api', 'fetchedAt', 'elapsedMs', 'dataMissing')} | {'ok': result['ok'], 'code': result['code']})
            if result['ok'] and not result['_meta'].get('dataMissing') and ttl > 0:
                now = time.monotonic()
                for old in list(self._cache):
                    created, lifetime, _ = self._cache[old]
                    if now-created >= lifetime:
                        del self._cache[old]
                self._cache[key] = (now, ttl, deepcopy(result))
                while len(self._cache) > self.settings.liangmai_cache_max_entries:
                    self._cache.popitem(last=False)
            if not result['ok']:
                self._stats['errors'] += 1
            return result
        finally:
            self._inflight.pop(key, None)

    async def _execute(self, api, params, timeout=None, on_attempt=None):
        if api == 'market_quote_multi':
            codes = list(dict.fromkeys(c.strip() for c in str(params['stock_codes']).split(',')))
            if not all(re.fullmatch(r'\d{6}', c) for c in codes):
                return self._error(api, 'invalid_request', '股票代码须为逗号分隔的6位代码', remoteCalls=0)
            return await self._batches(api, codes, timeout)
        return await self._request(api, params, timeout, on_attempt=on_attempt)

    def _deadline_stop(self):
        """True when the caller's hard stop instant has been reached. Judged
        against the real wall clock at the moment of each transport start."""
        guard = self._deadline.get() if hasattr(self, '_deadline') else getattr(self, '_transport_deadline', None)
        if guard is None:
            return False
        try:
            return datetime.now(SH) >= guard()
        except Exception:
            return False

    async def _batches(self, api, codes, timeout=None):
        rows, missing, errors = [], [], []
        remote_calls = 0
        stopped = False
        for i in range(0, len(codes), 20):
            batch = codes[i:i+20]
            # Hard stop before this batch's first wire byte: never send an
            # ordinary request at/after the deadline even mid-round.
            if self._deadline_stop():
                missing.extend(codes[i:])
                errors.append('deadline_exceeded')
                stopped = True
                break
            r = await self._request(api, {'stock_codes': ','.join(batch)}, timeout)
            remote_calls += r['_meta'].get('remoteCalls', 0)
            data = r.get('data')
            if not r['ok'] or not isinstance(data, list):
                missing.extend(batch)
                errors.append(r['code'] if not r['ok'] else 'invalid_response')
                if str(r['code']) in {'401', '403', '429', '60036', 'token_missing'}:
                    missing.extend(codes[i+20:])
                    break
                continue
            rows.extend(data)
            returned = {str(x.get('dm') or x.get('code') or x.get('c') or '').split('.')[0]
                        for x in data if isinstance(x, dict)}
            missing.extend(c for c in batch if c not in returned)
        meta = {'api': api, 'source': 'liangmai', 'cacheHit': False,
                'fetchedAt': datetime.now(timezone.utc).isoformat(), 'dataMissing': bool(missing or errors),
                'missingCodes': missing, 'batchErrors': errors, 'remoteCalls': remote_calls}
        if stopped:
            meta['deadlineStopped'] = True
            meta['batchTimeout'] = any(str(e) in ('deadline_exceeded', 'transport_error') for e in errors)
        return {'ok': not missing and not errors, 'code': 0 if not missing and not errors else 'partial_data',
                'msg': 'ok' if not missing and not errors else '部分股票未返回，请检查缺失列表', 'data': rows,
                '_meta': meta}

    async def _slot(self, api):
        now = time.monotonic()
        if self._pause_until > now:
            return self._pause_until-now
        snapshots = api in {'market_snapshot_all', 'market_quote_all'}
        if snapshots and self._snapshots.get(api,0)>now:
            return self._snapshots[api]-now
        interactive = foreground_chart.get() or snapshots
        # One host-wide, capacity-one bucket, never two additive rate limits.
        rate = (self._attempt_budget.minute_limit if interactive and not history_lane.get()
                else self._attempt_budget.safe_rate)
        with self._bucket.waiting(interactive):
            while True:
                lane = history_lane.get()
                if lane=='historical' and daily_history_active():
                    return 60.0
                interval = 60/history_rate(datetime.now(SH)) if lane else 0
                kind, seconds = await asyncio.to_thread(self._bucket.update,60/rate,history_interval=interval, interactive=interactive)
                if kind == 'cooldown':
                    self._pause_until = max(self._pause_until,time.monotonic()+seconds)
                    return seconds
                if kind == 'granted':
                    break
                await asyncio.sleep(seconds)
        return None

    def snapshot_eligible_at(self, api):
        """Monotonic deadline set when the existing shared bucket actually granted a slot."""
        deadline = max(self._snapshots.get(api,0), self._pause_until)
        if api in SNAPSHOTS:
            remaining = self.snapshot_circuit.status()['retry_after_seconds']
            if remaining:
                deadline = max(deadline, time.monotonic()+remaining)
        return deadline

    async def chart_request(self, api, params, *, timeout, on_attempt, priority="standard"):
        """One cancellable period-cache request using the application's shared quota."""
        try:
            name, normalized = prepare(api, params)
        except (ValueError, TypeError):
            return self._error(api, 'invalid_request', '图表请求参数有误', remoteCalls=0)
        if priority == 'rolling':
            codes = str(normalized.get('stock_codes','')).split(',')
            if (name!='market_quote_multi' or len(codes)>20 or len(set(codes))!=len(codes)
                    or not all(re.fullmatch(r'[0-9]{6}', code) for code in codes)):
                raise ValueError('invalid rolling quote batch')
        elif priority not in ("standard", "calibration"):
            raise ValueError("unknown request priority")
        def send():
            return self._request(name, normalized, timeout, attempts=1, on_attempt=on_attempt, priority=priority)

        # No replay cache. Only an identical, bounded native-minute read may
        # share a transport, with the original callback and quota attribution.
        visible = watched_chart.get()
        if not (name == 'kline_vip_history' and str(normalized.get('interval')) == '1'
                and normalized.get('st') and normalized.get('et')
                and (priority == 'calibration' or visible is not None)):
            return await send()
        key = (name, tuple(sorted((k, str(v)) for k,v in normalized.items())), timeout)
        task = self._inflight.get(key)
        joined = task is not None and not task.done() and not task.cancelling()
        if joined:
            self._stats['coalesced'] += 1
        else:
            task = asyncio.create_task(send())
            self._inflight[key] = task
            self._minute_waiters[task] = Counter()
            def finished(done):
                self._minute_waiters.pop(done, None)
                if self._inflight.get(key) is done:
                    del self._inflight[key]
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
        waiters = self._minute_waiters[task]
        waiters[visible] += 1
        try:
            out = deepcopy(await asyncio.shield(task))
            if joined:
                out['_meta'].update(coalesced=True, remoteCalls=0)
            return out
        finally:
            waiters[visible] -= 1
            if not task.done() and not waiters.total():
                task.cancel()

    async def _request(self, api, params, timeout=None, *, attempts=None, on_attempt=None, priority="standard"):
        if api not in SNAPSHOTS:
            return await self._send(api, params, timeout, attempts=attempts, on_attempt=on_attempt, priority=priority)
        circuit = self.snapshot_circuit
        try:
            reservation = circuit.reserve(api)
            state = circuit.status()
        except (OSError, ValueError):
            return self._error(api, 'circuit_state_unavailable', '全市场探测状态暂不可读', remoteCalls=0)
        if reservation is None:
            code = 'snapshot_cooldown' if state['failures']>=2 or state['inflight'] else 429
            # A local reservation refusal is not a vendor instruction: carrying its
            # wait time would let any caller pace an unrelated endpoint on it.
            # Only the vendor's own Retry-After reaches retryAfterSeconds.
            return self._error(api, code, '全市场截面等待下一次探测',
                               stale=True, remoteCalls=0, circuit=state['circuit'],
                               nextProbeAt=state['next_probe_at'], retryAfterSource='slot',
                               upstreamError=state['error_code'])
        sent = False
        error = 'deadline_exceeded'
        source_at = None
        provider_wait = 0
        primary_error = None
        scheduled = api == PRIMARY and isinstance(self._deadline.get(), SamplingWindow)
        now = datetime.fromtimestamp(circuit.clock(), SH)
        first = self._preference.first(now,state['failures']) if scheduled else api
        second = PRIMARY if first == ALTERNATE else ALTERNATE
        trace = self._round_trace.get()
        def start():
            nonlocal sent
            circuit.started(reservation, self.settings.liangmai_snapshot_cooldown, fallback=primary_error is not None)
            sent = True
            if trace is not None:
                trace.update(firstApi=first,sourceApi=second if primary_error else first)
            if on_attempt is not None:
                on_attempt()
        try:
            result = await self._send(first, params, min(45,timeout or 45) if first != api else timeout,
                                      attempts=1, on_attempt=start, priority=priority)
            if first != api:
                result['_meta']['sourceApi'] = first
            result, fault, stamp = self._check_tape(first, result, state, preferred=first!=api)
            # A 200 with expired, regressing or off-session data is also an
            # unusable sample. Allow one serial fallback only under a live
            # sampling deadline. Never retry a denied slot, probe or 429.
            bad_tape = scheduled and fault in {
                'source_stale','source_regressed','source_insufficient','empty_snapshot',
                'source_outside_session','recovery_coverage_insufficient','invalid_response'}
            if (api == PRIMARY and sent and state['failures'] < 2 and
                    (bad_tape or str(fault) in {'500','502','503','504','network_error'})
                    and result['_meta'].get('retryAfterSource') != 'provider'):
                primary_error = str(fault)
                if trace is not None:
                    trace['primaryError'] = primary_error
                standby = await self._standby(start,priority,second)
                if standby['_meta'].get('remoteCalls'):
                    standby['_meta'].update(primaryError=primary_error, sourceApi=second,
                                            remoteCalls=1+standby['_meta']['remoteCalls'])
                    result, fault, stamp = self._check_tape(second, standby, state, primary_error)
                    # A gateway 502 clears in seconds. When both legs hit one and
                    # the round still has room, give the first transport one more
                    # turn inside the same bounded budget instead of spending a
                    # whole backoff step on a transient error page.
                    if (str(fault) in {'500','502','503','504'}
                            and standby['_meta'].get('retryAfterSource') != 'provider'):
                        window = self._deadline.get()
                        room = ((window.standby_before()-datetime.now(SH)).total_seconds()
                                if isinstance(window, SamplingWindow) else 0)
                        if room >= 15:
                            again = await self._standby(start,priority,first,same_round=True)
                            if again['_meta'].get('remoteCalls'):
                                again['_meta'].update(primaryError=primary_error, sourceApi=first,
                                                      remoteCalls=standby['_meta']['remoteCalls']+again['_meta']['remoteCalls'])
                                result, fault, stamp = self._check_tape(first, again, state,
                                                                        primary_error, preferred=first!=api)
                else:
                    result['_meta']['standbySkipped'] = standby['_meta'].get('budgetScope','local')
            meta = result['_meta']
            error, source_at = fault, stamp
            if meta.get('retryAfterSource')=='provider' or str(error) in ('429','60036'):
                provider_wait = meta.get('retryAfterSeconds',0)
            if scheduled and sent:
                prior = state.get('last_source_at')
                advanced = stamp and (not prior or stamp > datetime.fromisoformat(prior))
                self._preference.observe(datetime.fromtimestamp(circuit.clock(),SH),first,
                    meta.get('sourceApi',first) if not error else None,meta.get('freshCodes',0),advanced)
            return result
        except asyncio.CancelledError:
            timer = self._round_timer.get()
            if timer is None or not timer.expired():
                # Shutdown/owner cancellation is not evidence of a failed probe.
                # Release only the lease; keep the last good timestamp, calls,
                # slot and any existing failure streak exactly as observed.
                sent = False
            raise
        finally:
            circuit.finish(reservation, sent, error, source_at=source_at, provider_wait=provider_wait)

    def _check_tape(self, api, result, state, primary_error=None, preferred=False):
        source_at = None
        meta = result['_meta']
        error = None if result['ok'] else result['code']
        if result['ok']:
            now = datetime.fromtimestamp(self.snapshot_circuit.clock(), SH)
            sample = market_sample(result.get('data'), now)
            source_at, sample_codes = sample.watermark, sample.valid_codes
            meta.update(sampleCodes=sample_codes,freshCodes=sample.fresh_codes,sampleWatermark=source_at.isoformat() if source_at else None,
                        sampleOutsideAt=sample.outside_at.isoformat() if sample.outside_at else None)
            if meta.get('dataMissing'):
                error = 'empty_snapshot'
            else:
                hm = now.strftime('%H:%M')
                trading = now.weekday()<5 and ('09:30'<=hm<'11:30' or '13:00'<=hm<'15:00')
                prior = datetime.fromisoformat(state['last_source_at']) if state['last_source_at'] else None
                # Outside the session the provider serves the day's closing tape,
                # stamped at or after the close (e.g. 15:35:22). Those stamps never
                # join the intraday watermark, so the closed tape is dated by its own
                # latest stamp: at/after the last accepted source it is the final close
                # and is accepted (the circuit recovers with the real close time);
                # earlier than the accepted source it is still a regression.
                closing = not trading and hm >= '15:00'
                tape_at = source_at or (sample.outside_at if closing else None)
                closed_tape = closing and tape_at is not None and (prior is None or tape_at >= prior)
                if tape_at and prior and tape_at < prior:
                    error = 'source_regressed'
                elif (trading or state['failures']) and source_at and (now-source_at).total_seconds()>120 and not closed_tape:
                    error = 'source_stale'
                elif not source_at and (state['failures'] or trading) and not closed_tape:
                    error = 'source_outside_session' if sample.outside_codes else 'source_insufficient'
                elif (primary_error or state['failures'] or preferred) and sample.fresh_codes < RECOVERY_CODES and not closed_tape:
                    error = 'recovery_coverage_insufficient'
                if error:
                    audit = result.get('data')
                    result = self._error(api, error, '全市场截面未取得足量新鲜报价', remoteCalls=meta.get('remoteCalls',1),
                                         stale=True, fetchedAt=meta.get('fetchedAt'),
                                         sampleCodes=sample_codes,freshCodes=sample.fresh_codes,sampleWatermark=meta['sampleWatermark'],
                                         sourceApi=meta.get('sourceApi',api),primaryError=primary_error)
                    result['_snapshot_audit'] = audit  # diagnostic only, never used as quote data
                elif closed_tape and not source_at and tape_at is not None:
                    # The final closing tape has no intraday watermark; record its own
                    # stamp so the next (possibly older, weaker) tape cannot replace it.
                    source_at = tape_at
        return result, error, source_at

    async def _standby(self, start, priority, alternate=ALTERNATE, *, same_round=False):
        window = self._deadline.get()
        if not isinstance(window, SamplingWindow):
            return await self._send(alternate, {}, 45, attempts=1, on_attempt=start, priority=priority, same_round=same_round)
        # Recheck after waiting for a wire slot AND before the actual send.
        # A local cutoff leaves the original provider error intact.
        before = window.standby_before()
        remaining = (before-datetime.now(SH)).total_seconds()
        token = self._deadline.set(window.standby_before)
        try:
            if remaining > 0:
                # Stop waiting for a permit early. Once sent, the outer round
                # timer still bounds the response. A local wait is not a
                # second transport or a replacement for the primary error.
                limit = asyncio.timeout(remaining)
                def sent():
                    limit.reschedule(None)
                    start()
                try:
                    async with limit:
                        return await self._send(alternate, {}, 45, attempts=1,
                                                on_attempt=sent, priority=priority, same_round=same_round)
                except asyncio.TimeoutError:
                    if not limit.expired():
                        raise
            return self._error(alternate,'deadline_exceeded','本轮剩余时间不足',
                               remoteCalls=0,budgetScope='standby_window')
        finally:
            self._deadline.reset(token)

    async def _send(self, api, params, timeout=None, *, attempts=None, on_attempt=None, priority="standard", same_round=False):
        waiters = self._minute_waiters.get(asyncio.current_task())
        def wire_lane():
            if api in SNAPSHOTS:
                return 'snapshot'
            if priority=='rolling':
                return 'rolling'
            visible = waiters[True] if waiters is not None else watched_chart.get()
            if visible:
                return 'watched_chart'
            if priority=='calibration':
                return 'calibration'
            return 'intraday_panel' if intraday_panel.get() else 'shared'
        urgent = foreground_chart.get() or wire_lane() != 'shared' or priority=="calibration" or (not history_lane.get() and api=="market_quote_multi")
        lane = wire_lane if protect_market_wire(datetime.now(SH)) else None
        async with self._wire_slots.take(urgent, lane=lane):
            marker = foreground_chart.set(urgent or wire_lane() != 'shared')
            try:
                return await self._send_permitted(api, params, timeout, attempts=attempts, on_attempt=on_attempt, priority=priority, same_round=same_round)
            finally:
                foreground_chart.reset(marker)

    async def _send_permitted(self, api, params, timeout=None, *, attempts=None, on_attempt=None, priority="standard", same_round=False):
        token = self.settings.liangmai_token
        if not token:
            return self._error(api, 'token_missing', '未配置 LIANGMAI_TOKEN', remoteCalls=0)
        if self._http is None:
            return self._error(api, 'not_connected', '量脉客户端尚未启动', remoteCalls=0)
        calls = 0
        max_attempts = attempts if attempts is not None else self.settings.liangmai_max_attempts
        for attempt in range(max_attempts):
            if (pause := self._attempt_budget.history_pause()):
                return self._error(api, 429, '开盘额度优先用于实时行情', budgetScope='opening_realtime',
                                   retryAfterSeconds=pause, remoteCalls=calls)
            try:
                remaining = await self._slot(api)
            except (sqlite3.Error,OSError):
                return self._error(api,'rate_limiter_unavailable','本地配额暂不可用',remoteCalls=calls)
            if remaining is not None:
                return self._error(api, 429, '调用冷却中，请稍后重试', retryAfterSeconds=round(remaining, 1), remoteCalls=calls)
            if self._deadline_stop():
                return self._error(api, 'deadline_exceeded', '已过本次采集硬截止，未发送请求', remoteCalls=calls)
            # A viewer can join or leave while waiting for a wire or token.
            waiters = self._minute_waiters.get(asyncio.current_task())
            visible = watched_chart.set(bool(waiters[True])) if waiters is not None else None
            try:
                denied = await self._attempt_budget.transport_start(api, priority, same_round=same_round)
            except (sqlite3.Error, OSError):
                return self._error(api, 429, "调用计数暂不可用", budgetScope="meter_busy", retryAfterSeconds=1, remoteCalls=calls)
            finally:
                if visible is not None:
                    watched_chart.reset(visible)
            if denied:
                scope, delay = denied
                return self._error(api, 429, "本时段调用额度已用完", budgetScope=scope, retryAfterSeconds=delay, remoteCalls=calls)
            calls += 1
            # Final guard immediately before the physical HTTP send (covers the
            # slot-wait gap between the batch-level check and the wire).
            if self._deadline_stop():
                return self._error(api, 'deadline_exceeded', '已过本次采集硬截止，未发送请求', remoteCalls=calls-1)
            self._stats['remoteCalls'] += 1
            if on_attempt is not None:
                on_attempt()
            provider_retry = None
            try:
                options = {'timeout': min(60, max(1, timeout))} if timeout is not None else {}
                wire_started = time.monotonic()
                response = await self._http.post(f'{self.gateway}/{api}', params={'token': token, 'api': api, **params}, **options)
                trace = self._round_trace.get()
                if api in SNAPSHOTS and trace is not None:
                    # Store only classifications. URLs, headers, body text and
                    # arbitrary vendor fields may contain credentials.
                    kind = response.headers.get('content-type','').split(';')[0].strip().lower()
                    trace.setdefault('http',[]).append(dict(
                        api=api,status=response.status_code,
                        mime=kind if kind in ('application/json','text/html','text/plain') else 'other',
                        bytes=len(response.content),elapsed_ms=round((time.monotonic()-wire_started)*1000),
                        retry_after='Retry-After' in response.headers))
                code = str(response.status_code)
                if response.status_code == 200:
                    try:
                        ok, code, data, codes = unpack(response.json())
                    except (ValueError, TypeError):
                        ok, code, data, codes = False, 'invalid_response', None, []
                    if ok:
                        return {'ok': True, 'code': 0, 'msg': 'ok', 'data': data,
                                '_meta': {'api': api, 'source': 'liangmai', 'cacheHit': False,
                                          'dataMissing': data is None or data == [] or data == {},
                                          'fetchedAt': datetime.now(timezone.utc).isoformat(),
                                          'upstreamCodes': codes, 'remoteCalls': calls, 'attempt': attempt+1}}
                if code in {'429', '60036'}:
                    pause = _retry_after(response.headers.get('Retry-After'))
                    self._pause_until = max(self._pause_until, time.monotonic()+pause)
                    try:
                        await asyncio.to_thread(self._bucket.update, 0, pause)
                    except (sqlite3.Error,OSError):
                        pass  # The process-local cooldown is already active.
                    return self._error(api, code, '量脉限流或IP限制，请检查账户出口IP与额度', retryAfterSeconds=pause, remoteCalls=calls)
                if api in {'market_snapshot_all','market_quote_all'} and response.headers.get('Retry-After'):
                    provider_retry = _retry_after(response.headers['Retry-After'])
                    self._snapshots[api] = max(self._snapshots.get(api,0),time.monotonic()+provider_retry)
                if code not in {'500', '502', '503', '504'}:
                    messages = {'401': '量脉认证失败', '403': '量脉权限或IP校验失败',
                                '404': '接口或数据不存在', '422': '量脉参数校验失败',
                                'invalid_response': '量脉响应结构无效'}
                    return self._error(api, code, messages.get(code, '量脉业务请求失败'), remoteCalls=calls)
            except httpx.RequestError as exc:
                # Never return exception strings: query URLs contain credentials.
                code = 'network_error'
                transport = type(exc).__name__
            if api in {'market_snapshot_all', 'market_quote_all'}:
                return self._error(api, code, '上游快照请求失败；保留原错误，等待冷却后再采集',
                                   retryAfterSeconds=provider_retry if provider_retry is not None else max(0,self.snapshot_eligible_at(api)-time.monotonic()),
                                   retryAfterSource='provider' if provider_retry is not None else 'slot', remoteCalls=calls,
                                   transport=transport if code=='network_error' else None)
            if attempt+1 < max_attempts:
                await asyncio.sleep(0.4 * (2**attempt))
        return self._error(api, code, '量脉请求重试后仍失败', remoteCalls=calls)

    def get_status(self):
        now = datetime.now(SH)
        return {'protocol': 'POST /api/gateway/{api}', 'catalogDate': CATALOG['retrieved'], 'catalogVerified': CATALOG.get('verified', CATALOG['retrieved']),
                'wireSlots': self._wire_slots.capacity,
                'backgroundSlots': self._wire_slots.capacity-(3 if protect_market_wire(now) else 1),
                'globalPeakPerMinute': self._attempt_budget.minute_limit,
                'safeRatePerMinute': self._attempt_budget.safe_rate,
                'backgroundHistoryPerMinute': min(history_rate(now),self._attempt_budget.safe_rate),
                'catalogEndpoints': len(CATALOG['endpoints']), 'tokenConfigured': bool(self.settings.liangmai_token),
                **self._stats, 'cacheEntries': len(self._cache), 'inflight': len(self._inflight),
                'retryAfterSeconds': max(0, round(self._pause_until-time.monotonic(), 1)),
                'recentCalls': list(self._recent)}


def _retry_after(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(value)-datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            seconds = 60.0
    return max(1, min(seconds, 3600))


liangmai = LiangmaiClient()
