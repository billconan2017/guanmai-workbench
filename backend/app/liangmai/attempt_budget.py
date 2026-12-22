"""Count transport starts on this host, never cache hits, shared waiters or denied slots."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime
import asyncio
import sqlite3
from zoneinfo import ZoneInfo
from app.liangmai.bucket import history_lane, foreground_chart
from app.liangmai.sampling_window import protect_market_wire

SH = ZoneInfo('Asia/Shanghai')
PEAK_LIMIT = 180
SAFE_LIMIT = 120
CALIBRATION_LIMIT = 60
ROLLING_RESERVE = 30
ROLLING_LIMIT = 60
SNAPSHOTS = {'market_snapshot_all','market_quote_all'}
# True = visible tail, False = repair of the same feed, None = unrelated caller.
watched_chart = ContextVar('watched_chart', default=None)
intraday_panel = ContextVar('intraday_panel', default=False)


def _lane(api, priority):
    if api in SNAPSHOTS:
        return 'snapshot'
    if priority == 'calibration':
        return priority
    if priority == 'rolling' and api=='market_quote_multi':
        return priority
    if watched_chart.get():
        return 'watched_chart'
    if intraday_panel.get():
        return 'intraday_panel'
    # Other urgent callers can use the peak cadence, not a dedicated reserve.
    return 'realtime' if foreground_chart.get() and not history_lane.get() else priority


def _capacity(now, rows, limit):
    """Current wall-clock minute only. A backup never satisfies the primary reserve."""
    seen = {kind for kind,api,n in rows if api != 'market_quote_all'}
    reserve = set()
    if protect_market_wire(now):
        lanes = ('snapshot', 'watched_chart', 'intraday_panel', 'calibration')
        reserve = set(lanes[:limit]) - seen
    used = sum(n for kind,api,n in rows)
    remaining = max(0,limit-used)
    return dict(minute_limit=limit, total_used=used, reserved=len(reserve),
                primary_started='snapshot' in seen, available=max(0,remaining-len(reserve)),
                panel_available=max(0,remaining-len(reserve-{'intraday_panel'}))), reserve


class AttemptBudget:
    def __init__(self,path,clock=None,*,peak_rate=PEAK_LIMIT,safe_rate=SAFE_LIMIT):
        self.path = path
        self.clock = clock or (lambda:datetime.now(SH))
        self.memory = None
        self.minute_limit = max(1,min(PEAK_LIMIT,peak_rate))
        self.safe_rate = max(1,min(SAFE_LIMIT,safe_rate,self.minute_limit))

    @contextmanager
    def database(self):
        if self.path is None:
            if self.memory is None:
                self.memory=sqlite3.connect(':memory:',check_same_thread=False)
            db=self.memory
        else:
            self.path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            # Never block the event loop on a SQLite lock; transport_start retries asynchronously.
            db=sqlite3.connect(self.path,timeout=0)
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("""CREATE TABLE IF NOT EXISTS gateway_attempts (
                    day TEXT, minute INTEGER, kind TEXT, api TEXT, n INTEGER NOT NULL,
                    PRIMARY KEY(day,minute,kind,api))""")
                db.execute('CREATE TABLE IF NOT EXISTS gateway_meter (id INTEGER PRIMARY KEY, since TEXT)')
                db.execute('INSERT OR IGNORE INTO gateway_meter VALUES(1,?)',(self.clock().isoformat(),))
                yield db
        finally:
            if self.path is not None:
                db.close()

    def history_pause(self, now=None):
        if not history_lane.get():
            return 0
        now = (now or self.clock()).astimezone(SH)
        minute = now.hour*60+now.minute
        return (600-minute)*60-now.second if now.weekday()<5 and 570<=minute<600 else 0

    async def transport_start(self, api, priority, *, same_round=False):
        # Other processes hold the transaction only while they record a permit.
        # Yield for short collisions; a persistent lock or storage error fails closed.
        for delay in (.01, .02, .04, .08, None):
            try:
                return self.start(api, priority, same_round=same_round)
            except sqlite3.OperationalError as exc:
                locked = (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                if not locked or delay is None:
                    raise
                await asyncio.sleep(delay)

    @staticmethod
    def _rows(db, now):
        return db.execute("""SELECT kind,api,n FROM gateway_attempts WHERE day=? AND minute=?""",
                          (now.date().isoformat(), now.hour*60+now.minute)).fetchall()

    def capacity(self, at):
        with self.read_database() as db:
            return _capacity(at,self._rows(db,at),self.minute_limit)[0]

    def start(self,api,priority,*,same_round=False):
        now=self.clock().astimezone(SH)
        if (remaining := self.history_pause(now)):
            return 'opening_realtime',remaining
        day=now.date().isoformat()
        minute=now.hour*60+now.minute
        kind=_lane(api,priority)
        wait=60-now.second
        with self.database() as db:
            rows=self._rows(db,now)
            capacity,reserve=_capacity(now,rows,self.minute_limit)
            # Recheck under BEGIN IMMEDIATE. Workers and other processes
            # can consume permits between the outer check and wire start.
            if kind=='rolling' and capacity['available']<=ROLLING_RESERVE:
                return 'rolling_reserve',wait
            # The once-per-minute primary reserve protects the opening auction.
            # An in-round failover retry after a gateway 502 is the same sample,
            # not a new poll: it still spends the global minute budget below.
            if api=='market_snapshot_all' and protect_market_wire(now) and capacity['primary_started'] and not same_round:
                return 'opening_snapshot_minute',wait
            count=sum(n for k,a,n in rows if k==kind)
            if kind=='rolling' and count>=ROLLING_LIMIT:
                return 'rolling_minute',wait
            if kind=='calibration' and count>=CALIBRATION_LIMIT:
                return 'calibration_minute',wait
            if kind=='standard' and count>=self.safe_rate:
                return 'background_minute',wait
            # A standby counts toward the global limit without claiming the primary.
            role='standby' if api=='market_quote_all' else kind
            if capacity['total_used']+len(reserve-{role})>=self.minute_limit:
                return 'gateway_minute',wait

            db.execute("""INSERT INTO gateway_attempts VALUES(?,?,?,?,1)
                       ON CONFLICT(day,minute,kind,api) DO UPDATE SET n=n+1""",(day,minute,kind,api))
        return None

    @contextmanager
    def read_database(self):
        if self.path is None or not self.path.exists():
            with self.database() as db:
                yield db
            return
        # Inspectors do not take the writer lock away from the snapshot producer.
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='gateway_meter'").fetchone():
                yield db
                return
        with self.database() as db:
            yield db

    def panel_counts(self,day,apis):
        with self.read_database() as db:
            placeholders=','.join('?' for _ in apis)
            return dict(db.execute(f'SELECT api,sum(n) FROM gateway_attempts WHERE day=? AND api IN ({placeholders}) GROUP BY api',(day,*apis)))

    def opening(self, day):
        with self.read_database() as db:
            rows=db.execute("""SELECT minute,kind,api,n FROM gateway_attempts WHERE day=?
                            AND minute BETWEEN 570 AND 599 ORDER BY minute,kind,api""",(day,)).fetchall()
            since=db.execute('SELECT since FROM gateway_meter WHERE id=1').fetchone()[0]
        now=self.clock().astimezone(SH)
        start=datetime.fromisoformat(day+'T09:30:00').replace(tzinfo=SH)
        through=start.replace(hour=10,minute=0)
        covers_start=datetime.fromisoformat(since)<=start
        return dict(day=day,start=start.isoformat(),end=through.isoformat(),meter_since=since,
                    covers_start=covers_start,complete=covers_start and now>=through,
                    minute_limit=self.minute_limit,limit=30*self.minute_limit,safe_rate=self.safe_rate,
                    observed_attempts=sum(r[3] for r in rows),
                    by_minute=[dict(minute=f'{m//60:02}:{m%60:02}',kind=k,api=a,calls=n) for m,k,a,n in rows])
