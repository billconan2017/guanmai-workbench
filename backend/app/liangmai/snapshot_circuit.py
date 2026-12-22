"""One durable circuit for both full-market endpoints and all local gateway clients."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import copy
import json
import logging
import math
import os
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from app.liangmai.parsing import number, snapshot_records
from app.services.data_evidence import SH, quote_time

log = logging.getLogger(__name__)
# Count failed *rounds*, not individual primary and standby transports. A
# sustained outage must leave three full minutes quiet before the first probe.
# Every wait stays within one minute of the normal cadence: a longer quiet
# window leaves visible holes in the intraday chart, so a recoverable outage
# costs more than the identical request the provider already rate-limits.
# Explicit vendor Retry-After still wins over these values.
BACKOFF = (15, 180, 60, 60, 90, 120)
RECOVERY_CODES = 4500
A_SHARE_PREFIXES = ('00','30','60','68','43','83','87','88','92')
# The primary and standby share a single bounded 110s budget; release an
# abandoned reservation even if its owning process crashed.
LEASE_SECONDS = 130


def in_source_session(stamp):
    minute = stamp.hour * 60 + stamp.minute
    return 555 <= minute <= 690 or 780 <= minute <= 900


@dataclass
class MarketSample:
    watermark: datetime | None
    valid_codes: int
    outside_codes: int
    points: dict
    fresh_codes: int
    # Latest source stamp carried outside the exchange session (the post-close
    # closing tape). Its rows never enter the intraday watermark above; the
    # stamp exists only so a close tape can be dated against the stored close.
    outside_at: datetime | None = None


def market_sample(payload, now, *, with_points=False):
    """Source timing and eligibility are identical in the circuit, receipt and minute store."""
    stamps, points, outside, outside_stamps = {}, {}, set(), []
    for row in snapshot_records(payload):
        stamp = quote_time(row.get('t'))
        if not stamp or stamp.date() != now.date() or stamp > now:
            continue
        code = row['code']
        valid = number(row.get('pc')) is not None and (number(row.get('p')) or 0) > 0 and (number(row.get('v')) or 0) > 0
        if not in_source_session(stamp):
            outside_stamps.append(stamp)
            if valid:
                outside.add(code)
            continue
        if with_points:
            points[code,stamp] = valid or points.get((code,stamp),False)
        if valid:
            stamps[code] = max(stamp, stamps.get(code, stamp))
    watermark = sorted(stamps.values(), reverse=True)[999] if len(stamps) >= 1000 else None
    fresh_codes = sum(code.startswith(A_SHARE_PREFIXES) and (now-stamp).total_seconds() <= 120
                      for code,stamp in stamps.items())
    return MarketSample(watermark, len(stamps), len(outside), points, fresh_codes,
                        max(outside_stamps) if outside_stamps else None)


def market_stamp(payload, now):
    return market_sample(payload, now).watermark


def _iso(seconds):
    return datetime.fromtimestamp(seconds, SH).isoformat() if seconds else None


class SnapshotCircuit:
    def __init__(self, path=None, clock=None):
        self.path = Path(path) if path is not None else None
        self.clock = clock or time.time
        self.memory = {}

    @contextmanager
    def _state(self, write=False):
        if self.path is None:
            yield self.memory
            return
        if not write:
            try:
                state = json.loads(self.path.read_bytes())
            except FileNotFoundError:
                state = {}
            if not isinstance(state,dict):
                raise ValueError('invalid snapshot circuit state')
            yield state
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Two producers cannot reserve the same probe. Readers see complete
        # revisions via rename. Never hold a file lock across network or DB I/O.
        with self.path.with_suffix('.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    state = json.loads(self.path.read_bytes())
                except FileNotFoundError:
                    state = {}
                if not isinstance(state, dict):
                    raise ValueError('invalid snapshot circuit state')
                before = copy.deepcopy(state)
                yield state
                if before != state:
                    with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as temp:
                        tmp = temp.name
                        try:
                            temp.write(json.dumps(state, ensure_ascii=False, allow_nan=False).encode())
                            temp.flush()
                            os.replace(tmp, self.path)
                        finally:
                            if os.path.exists(tmp):
                                os.unlink(tmp)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _event(self, state, kind, now, code=None):
        event = dict(kind=kind, at=_iso(now), error_code=code,
                     api=state.get('api'), failures=state.get('failures', 0),
                     next_probe_at=_iso(max(state.get('until',0),state.get('slot_until',0))))
        state['events'] = (state.get('events', []) + [event])[-32:]
        log.warning('全市场行情 %s at=%s error=%s failures=%s next_probe=%s',
                    kind, event['at'], code, event['failures'], event['next_probe_at'])

    def reserve(self, api):
        now = self.clock()
        with self._state(write=True) as state:
            if max(state.get('until', 0), state.get('slot_until', 0), state.get('lease_until', 0)) > now:
                return None
            token = uuid4().hex
            state.update(owner=token, api=api, lease_until=now+LEASE_SECONDS)
            if state.get('failures', 0) >= 2:
                self._event(state, 'probe', now, state.get('error'))
            return token

    def started(self, token, cadence, *, fallback=False):
        with self._state(write=True) as state:
            if state.get('owner') == token:
                state['calls'] = state.get('calls', 0)+1
                if not fallback:
                    state['slot_until'] = self.clock()+cadence
                else:
                    self._event(state, 'failover', self.clock())

    def finish(self, token, attempted, error=None, source_at=None, provider_wait=0):
        now = self.clock()
        with self._state(write=True) as state:
            if state.get('owner') != token:
                return
            state.pop('owner', None)
            state.pop('lease_until', None)
            if not attempted:
                return
            if not error:
                had_failure = bool(state.get('failures'))
                state.update(failures=0, until=0, error=None)
                if source_at:
                    state['source_at'] = source_at.timestamp()
                if had_failure:
                    state['recovered_at'] = now
                    self._event(state, 'recovered', now)
                return
            code = str(error)
            # Only a normalized error code is persisted, never a URL or provider payload.
            code = code if code.isascii() and code.replace('_', '').isalnum() and len(code)<=48 else 'upstream_error'
            failures = state['failures'] = state.get('failures', 0)+1
            state['error'] = code
            # A failed round releases its normal cadence slot. Explicit vendor
            # Retry-After remains binding, including across worker restarts.
            state['slot_until'] = 0
            state['until'] = now+max(BACKOFF[min(failures-1, len(BACKOFF)-1)], provider_wait)
            self._event(state, 'cooldown' if failures >= 2 else 'failure', now, code)

    def status(self):
        try:
            return self._read_status()
        except (ValueError, OSError, TypeError):
            # An unreadable control file cannot authorize a transport or blank the page.
            return dict(circuit='cooldown', failures=2, inflight=False,
                        next_probe_at=_iso(self.clock()+60), retry_after_seconds=60,
                        last_recovery_at=None,last_source_at=None,error_code='circuit_state_unavailable',
                        upstream_calls=None,transitions=[])

    def _read_status(self):
        now = self.clock()
        with self._state() as state:
            failures = state.get('failures', 0)
            until = max(state.get('until', 0), state.get('slot_until', 0))
            inflight = state.get('lease_until', 0) > now
            phase = 'probing' if failures>=2 and (inflight or until<=now) else 'cooldown' if failures>=2 else 'closed'
            return dict(circuit=phase, failures=failures, inflight=inflight,
                        next_probe_at=_iso(until), retry_after_seconds=max(0, math.ceil(until-now)),
                        last_recovery_at=_iso(state.get('recovered_at')), last_source_at=_iso(state.get('source_at')),
                        error_code=state.get('error'), upstream_calls=state.get('calls', 0),
                        transitions=list(state.get('events', [])))
