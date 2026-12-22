"""A time budget for a physical full-market poll, never a quote timestamp."""
from dataclasses import dataclass
from datetime import datetime, timedelta


OPENING_SECONDS = 58
ROUND_SECONDS = 77
STANDBY_MIN_SECONDS = 15


@dataclass(frozen=True)
class SamplingWindow:
    start_before: datetime
    finish_by: datetime
    primary_before: datetime | None = None

    def __call__(self):
        return self.primary_before or self.start_before

    def standby_before(self):
        return min(self.start_before, self.finish_by - timedelta(seconds=STANDBY_MIN_SECONDS))


def sampling_window(now):
    """Shanghai session clock. The same budget covers queueing and both sources.

    The 12/11 successful transport P95 exceeded 45 s in two hours. Keep the
    primary's 55 s allowance, but never stack another 45 s on top. Successful
    standby responses took up to 23.5 s before 10:00 and 41.7 s afterwards.
    Leave room after a typical ~33 s primary failure outside the opening.
    A :20 launch finishes by the next :18. Give late starts the same budget:
    forcing a fixed :18 after a failure and a 15s cooldown lost two actual
    recoveries in the historical latency replay. No new transport
    at recess; an in-flight last-minute packet can still land up to 30 s late.
    """
    if now.weekday() >= 5:
        return None
    minute = now.hour * 60 + now.minute
    if 570 <= minute < 690:
        end = now.replace(hour=11, minute=30, second=0, microsecond=0)
    elif 780 <= minute < 900:
        end = now.replace(hour=15, minute=0, second=0, microsecond=0)
    else:
        return None
    finish = min(now + timedelta(seconds=ROUND_SECONDS), end + timedelta(seconds=30))
    if minute < 600:
        finish = min(finish, now + timedelta(seconds=OPENING_SECONDS))
    primary = min(end, finish - timedelta(seconds=STANDBY_MIN_SECONDS))
    if minute < 600:
        primary = min(primary,now.replace(second=0,microsecond=0)+timedelta(minutes=1))
    return SamplingWindow(min(end, finish), finish, primary)


def safe_transport_code(value):
    """Only publish known codes, never an arbitrary vendor string."""
    if value is None:
        return None
    code = str(value)
    if code.isascii() and code.isdigit() and len(code)<=5:
        return code
    return code if code in {
        'local','standby_window','meter_busy','gateway_minute','opening_snapshot_minute',
        'network_error','deadline_exceeded','source_stale','source_insufficient',
        'source_regressed','source_outside_session','recovery_coverage_insufficient',
        'invalid_response','empty_snapshot','closed_session_tape','rate_limiter_unavailable',
    } else 'other'


def protect_market_wire(at):
    # Drain long-running traffic before the first sample of either session.
    hm = at.strftime('%H:%M')
    return at.weekday() < 5 and ('09:28' <= hm < '11:30' or '12:58' <= hm < '15:00')


PRIMARY = 'market_snapshot_all'
ALTERNATE = 'market_quote_all'


class SnapshotPreference:
    """A short, non-persistent preference, never a second poll or a retry budget."""
    def __init__(self):
        self.until = None
        self.recent_good = []
        self.left = 0

    def first(self, now, failures):
        if failures or not self.left or not self.until or now >= self.until:
            self.left = 0
            # Still one probe per cooldown. Prefer the source that actually
            # advanced the majority of the last three full packets this session.
            # With insufficient evidence keep the original probe rotation.
            hm = now.strftime('%H:%M')
            if '10:00' <= hm < '11:30' or '13:00' <= hm < '15:00':
                start = now.replace(hour=13 if now.hour >= 13 else 10, minute=0, second=0, microsecond=0)
                floor = max(start, now - timedelta(minutes=20))
                recent = [api for at, api in self.recent_good if floor <= at <= now]
                if failures == 2 and len(recent) == 3 and recent.count(ALTERNATE) >= 2:
                    return ALTERNATE
                if failures >= 4 and failures % 2 == 0:
                    return ALTERNATE
            return PRIMARY
        self.left -= 1
        return ALTERNATE

    def observe(self, now, first, received, fresh, advanced):
        if received in (PRIMARY, ALTERNATE) and advanced and (fresh or 0) >= 5000:
            self.recent_good = (self.recent_good + [(now, received)])[-3:]
        if received != ALTERNATE or (fresh or 0) < 5000 or not advanced:
            self.left = 0
            return
        if first != PRIMARY:
            return  # A good preferred response cannot renew its own lease.
        hm = now.strftime('%H:%M')
        if '10:00' <= hm < '11:30':
            end = now.replace(hour=11, minute=30, second=0, microsecond=0)
        elif '13:00' <= hm < '15:00':
            end = now.replace(hour=15, minute=0, second=0, microsecond=0)
        else:
            return
        self.until = min(end, now + timedelta(seconds=120))
        self.left = 2

def trace_wire(at, first_at, endpoint):
    """Match a transport to its round even if shutdown precedes the receipt."""
    import json
    import os
    from pathlib import Path
    if endpoint not in (PRIMARY, ALTERNATE):
        return
    stamp = datetime.fromisoformat(at)
    start = datetime.fromisoformat(first_at)
    root = Path(os.getenv('GUANMAI_HEALTH_ROOT',Path.home()/'.local/share/guanmai/health'))
    from app.services.data_evidence import SH
    path = root/'sampling'/(stamp.astimezone(SH).date().isoformat()+'-wires.jsonl')
    path.parent.mkdir(exist_ok=True,parents=True,mode=0o700)
    data = dict(started_at=start.isoformat(), wire_at=stamp.isoformat(), api=endpoint)
    with open(path,'a',encoding='utf-8',opener=lambda p,f:os.open(p,f,0o600)) as stream:
        stream.write(json.dumps(data,separators=(',', ':'))+'\n')
