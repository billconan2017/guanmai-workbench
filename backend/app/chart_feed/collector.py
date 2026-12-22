"""APScheduler drives a host-local, read-only market-data collection queue."""
import asyncio
from contextlib import closing
from collections import deque
from datetime import date, datetime, timedelta
import fcntl
import json
import logging
import re
import sqlite3
import time

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import text

from app.database import engine
from app.liangmai.client import liangmai
from app.services.data_evidence import SH, quote_time
from app.services.market_session import session_state, stored_calendar
from .cache import ttl_singleflight
from .models import check_code, check_day
from .provider import LiangmaiProvider
from .period_warmer import PeriodWarmer, WATCH_PERIODS
from .store import ParquetStore
from .snapshot_jobs import default_jobs

POLL = 3
LEASE = 180
MAX_WATCH = 16
AUTO_LIMIT = 8
PER_ROUND = 2
MAX_STARTS_PER_MINUTE = 12
YOUZI_REGULAR_SECOND = 53
YOUZI_MAX_AGE = 90  # Existing live-sample limit, never extend the source clock.
YOUZI_MIN_COVERAGE = 5000
YOUZI_MISSING_SECOND = 18
YOUZI_SAMPLE_SECOND = 38


def _youzi_coverage(payload, observed, minute, next_poll):
    """Count actual per-code clocks, separately from coverage at the next poll."""
    by_code = {}
    for row in payload:
        code = row.get('dm')
        stamp = quote_time(row.get('t'))
        if (not code or row.get('src','youzi')!='youzi' or not stamp or stamp > observed or stamp.date() != minute.date()
                or (row.get('p') or 0) <= 0 or (row.get('v') or 0) <= 0
                or (row.get('amt') or 0) <= 0 or row.get('pc') is None):
            continue
        if code not in by_code or stamp > by_code[code]:
            by_code[code] = stamp
    floor = next_poll - timedelta(seconds=YOUZI_MAX_AGE)
    end = minute + timedelta(minutes=1)
    return (sum(minute <= t < end for t in by_code.values()),
            sum(t >= floor for t in by_code.values()))


def day_text(value):
    return check_day(value.isoformat() if isinstance(value, date) else value)


def empty_status(code, day):
    return dict(code=code, day=day, status='pending', reason=None, frequency=None,
                source_time=None, checked_at=None, revision=0, rows=0, failures=0, daily_status=None)


def last_due(now, day, frequency):
    """Latest completed bar (including the closing print), with five seconds for publication."""
    if day < now.date().isoformat():
        return day + ' 15:00:00'
    cutoff = now - timedelta(seconds=5)
    if day != cutoff.date().isoformat() or cutoff.strftime('%H:%M') < '09:30':
        return None
    hm = cutoff.strftime('%H:%M')
    if '11:30' <= hm < '13:01':
        return day + ' 11:30:00'
    if hm >= '15:00':
        return day + ' 15:00:00'
    step = 5 if frequency=='5m' else 1
    if step==5 and hm<'09:35':
        return None
    if step==5 and '13:01' <= hm < '13:05':
        return day + ' 11:30:00'
    return cutoff.replace(minute=cutoff.minute//step*step, second=0).strftime('%Y-%m-%d %H:%M:%S')


def trading_phase(now):
    hm = now.strftime('%H:%M')
    return ('09:30' <= hm <= '11:30' or '13:00' <= hm <= '15:00')


async def selected_codes(day):
    async with engine.connect() as db:
        positions=(await db.execute(text("SELECT state->'positions' FROM wb_sim_account WHERE id=1"))).scalar() or []
        signals=(await db.execute(text("""SELECT code FROM wb_paper_signals WHERE trade_date=:day
            GROUP BY code ORDER BY max(created_at) DESC, code LIMIT :cap"""),dict(day=day, cap=AUTO_LIMIT))).scalars().all()
    held=[p.get('code') for p in positions if not p.get('closed_at') and (p.get('shares') or 0)>0]
    return list(dict.fromkeys(c for c in held+list(signals) if isinstance(c,str) and re.fullmatch('[0-9]{6}',c)))[:AUTO_LIMIT]


class Control:
    """Short SQLite transactions for bounded cross-worker subscriptions and persistent status."""
    def __init__(self, root):
        self.root=root
        root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.path=root/'_collector.sqlite3'
        with closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript("""
                CREATE TABLE IF NOT EXISTS watches (code TEXT, day TEXT, expires REAL, PRIMARY KEY(code,day));
                CREATE TABLE IF NOT EXISTS attempts (code TEXT, day TEXT, next_due REAL, details TEXT, PRIMARY KEY(code,day));
                CREATE TABLE IF NOT EXISTS heartbeat (id INTEGER PRIMARY KEY, stamp TEXT);
            """)

    def connect(self):
        return sqlite3.connect(self.path,timeout=3)

    def register(self, code, day, now):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM watches WHERE expires<=?',(now,))
            exists=db.execute('SELECT 1 FROM watches WHERE code=? AND day=?',(code,day)).fetchone()
            if not exists and db.execute('SELECT count(*) FROM watches').fetchone()[0]>=MAX_WATCH:
                return False
            db.execute('INSERT OR REPLACE INTO watches VALUES(?,?,?)',(code,day,now+LEASE))
        return True

    def queue_chart_gap(self, code, day, now):
        """Lease one missing chart in the existing collector. Never wait for data on GET."""
        with closing(self.connect()) as db:
            saved=db.execute('SELECT next_due,details FROM attempts WHERE code=? AND day=?',(code,day)).fetchone()
        if saved and saved[0] > now+60:
            return {'state':'cooldown','retry_at':datetime.fromtimestamp(saved[0],SH).isoformat()}
        if saved and json.loads(saved[1]).get('failures',0)>=2 and saved[0]>now:
            return {'state':'cooldown','retry_at':datetime.fromtimestamp(saved[0],SH).isoformat()}
        return {'state':'queued' if self.register(code,day,now) else 'limited'}

    def status(self, code, day):
        with closing(self.connect()) as db:
            row=db.execute('SELECT details FROM attempts WHERE code=? AND day=?',(code,day)).fetchone()
        return json.loads(row[0]) if row else empty_status(code,day)

    def leased(self, code, day, now):
        with closing(self.connect()) as db:
            return db.execute('SELECT 1 FROM watches WHERE code=? AND day=? AND expires>?',
                              (code, day, now.timestamp())).fetchone() is not None

    def save(self, state, next_due):
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO attempts VALUES(?,?,?,?)',
                       (state['code'],state['day'],next_due,json.dumps(state,ensure_ascii=False)))

    def work(self, now, auto, allow_live, *, running=(), with_priority=False):
        day=now.date().isoformat()
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO heartbeat VALUES(1,?)',(now.isoformat(),))
            views=list(db.execute('SELECT code,day FROM watches WHERE expires>? ORDER BY expires DESC',(now.timestamp(),)))
            # Keep unfinished windows across lease expiry and restarts. Only
            # repair the minutes actually requested, not the rest of the day.
            pending = []
            if allow_live and '10:00' <= now.strftime('%H:%M') <= '15:10':
                pending = list(db.execute("""SELECT code,day FROM attempts
                    WHERE day=? AND next_due<=? AND json_extract(details,'$.repair_until') IS NOT NULL
                    ORDER BY next_due LIMIT ?""", (day,now.timestamp(),MAX_WATCH)))
            keys=list(dict.fromkeys(views+[(code,day) for code in auto]+pending))
            due=[]
            for rank,(code,requested) in enumerate(keys):
                if (code,requested) in running or (requested==day and not allow_live):
                    continue
                row=db.execute('SELECT next_due FROM attempts WHERE code=? AND day=?',(code,requested)).fetchone()
                next_due=row[0] if row else 0
                if next_due<=now.timestamp():
                    live_watch = requested == day and (code,requested) in views
                    due.append((not live_watch,next_due,rank,code,requested))
        chosen=sorted(due)[:PER_ROUND]
        if with_priority:
            return [(code,d,not background) for background,_,_,code,d in chosen]
        return [(code,d) for _,_,_,code,d in chosen]

    def summary(self, now):
        with closing(self.connect()) as db:
            tick=db.execute('SELECT stamp FROM heartbeat WHERE id=1').fetchone()
            active=db.execute('SELECT count(*) FROM watches WHERE expires>?',(now,)).fetchone()[0]
            recent=db.execute("SELECT details FROM attempts ORDER BY json_extract(details,'$.checked_at') DESC LIMIT 16").fetchall()
        return dict(last_tick=tick[0] if tick else None,active_watches=active,recent=[json.loads(r[0]) for r in recent])


class Collector:
    def __init__(self, provider=None, store=None, clock=None):
        self.provider=provider if provider is not None else LiangmaiProvider()
        self.store=store if store is not None else ParquetStore()
        self.clock=clock or (lambda:datetime.now(SH))
        self.control=Control(self.store.root)
        self._leader=None
        self.scheduler=None
        self._run=ttl_singleflight(8,cache_if=lambda r:r['status']=='fresh')(self._collect)
        self._universe=ttl_singleflight(30)(selected_codes)
        self._calendar=ttl_singleflight(60)(stored_calendar)
        self._task=None
        self._starts=deque()
        self._running={}
        self._automatic=set()
        self.period_warmer=PeriodWarmer()
        self._snapshot_jobs=None
        self._panel_loop=None
        self._panel_wake_pending=False
        self._history_task=None

    @property
    def snapshot_jobs(self):
        if self._snapshot_jobs is None:
            self._snapshot_jobs = default_jobs(self._wake_market_panels)
        return self._snapshot_jobs

    def _wake_market_panels(self):
        # A newly admitted local key advances the existing interval job. Other
        # processes leave their shared marker for the elected worker's next tick.
        if self._leader is None or self._panel_loop is None or self._panel_wake_pending:
            return
        self._panel_wake_pending = True
        self._panel_loop.call_soon_threadsafe(self._advance_panel_job)

    def _advance_panel_job(self):
        self._panel_wake_pending = False
        if self.scheduler is not None and self.scheduler.running:
            self.scheduler.modify_job('market-panel-backfill', next_run_time=self.clock())

    async def intraday_market_panel(self,name):
        # These dated Liangmai flow boards publish after the close. Before
        # release they return yesterday's ranking or time out, consuming slots
        # needed for live quotes. Keep the separately scheduled EOD archive.
        from app.services.market_panels import RELEASE_ONLY, RELEASE_TIMES
        if (name == 'capital-flow' and name in RELEASE_ONLY
                and self.clock().strftime('%H:%M') < RELEASE_TIMES[name]):
            return
        if self._elect():
            await self.snapshot_jobs.run_intraday(name,self._calendar)

    async def archive_auction_members(self):
        from app.services.market_session import session_state
        from .sector_members import capture, preserve_late_boards
        now = self.clock()
        day = now.date().isoformat()
        if now.weekday() >= 5 or not self._elect() or session_state(day, await self._calendar())['state'] != 'open':
            return
        if now.hour == 9 and 27 <= now.minute < 30:
            await capture(day, budget=(now.replace(minute=30, second=0, microsecond=0)-now).total_seconds())
        elif now.hour == 15 and now.minute >= 55:
            await preserve_late_boards(day)
            await capture(day, budget=360)

    async def youzi_auction(self):
        """09:26 采全市场 09:25 竞价快照（柚子 a0051）：量脉只有板块级与逐笔，没有全市场竞价。

        上游实测 09:26:20 还没发布（返回「暂无数据，稍等10秒再试」），按提示每 15 秒重试，
        最多 4 次（覆盖到约 09:27:30）。成功一次即归档当日并退出。
        """
        from app.services.market_session import session_state
        now = self.clock()
        day = now.date().isoformat()
        if now.weekday() >= 5 or not self._elect() or session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.youzi import service as youzi_service
        log = logging.getLogger(__name__)
        for attempt in range(1, 5):
            try:
                result = await youzi_service.auction_snapshot(day, refresh=True)
            except Exception as exc:  # noqa: BLE001 — 定时任务不能把调度器带崩
                log.warning('柚子全市场竞价快照异常 %s (%s)', day, type(exc).__name__)
                result = {'ok': False, 'reason': '采集或归档异常'}
            if result.get('ok') and result.get('status') == 'ready':
                return
            if result.get('code') in ('not_configured','expired','access_denied','invalid_key'):
                log.info('柚子全市场竞价暂停 %s (%s)', day, result['code'])
                return
            log.warning('柚子全市场竞价快照未就绪 %s（第 %d/%d 次）: %s',
                        day, attempt, 4, result.get('reason') or result.get('code'))
            if attempt < 4:
                await asyncio.sleep(15)

    async def collect_local_panels(self):
        """Refresh low-frequency reference data outside the HTTP request path."""
        now=self.clock()
        if now.weekday()>=5 or not '08:00'<=now.strftime('%H:%M')<='22:00' or not self._elect():
            return
        from app.youzi import local_panels
        jobs=[local_panels.collect]
        if now.strftime('%H:%M') in ('08:30','15:50'):
            if session_state(now.date().isoformat(),await self._calendar())['state']=='open':
                from app.services import sector_catalog,trader_styles
                jobs.extend((sector_catalog.refresh,trader_styles.ensure))
        calls=[jobs[0](now),*(fn() for fn in jobs[1:])]
        results=await asyncio.gather(*calls,return_exceptions=True)
        for job,result in zip(jobs,results):
            if isinstance(result,Exception):
                logging.getLogger(__name__).warning('本地面板采集失败 %s.%s (%s)',
                    job.__module__,job.__name__,type(result).__name__)

    async def youzi_market_daily(self):
        """16:30 起采柚子全市场日K（含涨跌停价/复权因子/停牌ST）：量脉涨跌停价历史只返回旧日期。
        上游盘后约 15:50 更新，未发布时 market_daily 返回 empty，不归档昨日数据；16:30/17:30/18:30 各试一次。"""
        now = self.clock()
        day = now.date().isoformat()
        if now.weekday() >= 5 or not self._elect():
            return
        if session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.youzi import market as youzi_market
        try:
            result = await youzi_market.market_daily(day, refresh=True)
            if result.get('status') != 'ready':
                logging.getLogger(__name__).warning('柚子全市场日K 尚未就绪 %s: %s', day, result.get('reason'))
        except Exception as exc:  # noqa: BLE001 — 定时任务不能把调度器带崩
            logging.getLogger(__name__).warning('柚子全市场日K异常 %s (%s)', day, type(exc).__name__)

    async def youzi_fund_daily(self):
        """16:32 起采柚子全市场日级资金并归档：源接口只有当日实时快照，不归档就没有跨日历史。"""
        now = self.clock()
        day = now.date().isoformat()
        if now.weekday() >= 5 or not self._elect():
            return
        from app.services.market_session import session_state
        if session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.youzi import market as youzi_market
        try:
            result = await youzi_market.fund_daily(day, refresh=True)
            if result.get('status') != 'ready':
                logging.getLogger(__name__).warning('柚子全市场资金尚未就绪 %s: %s', day, result.get('reason'))
        except Exception as exc:  # noqa: BLE001 — 定时任务不能把调度器带崩
            logging.getLogger(__name__).warning('柚子全市场资金异常 %s (%s)', day, type(exc).__name__)

    async def youzi_sector_fund(self):
        """收盘后把同花顺行业/概念资金归档（源接口只保留最新一个已发布交易日，约 15:10 更新当日）。"""
        now = self.clock()
        day = now.date().isoformat()
        if now.weekday() >= 5 or not self._elect():
            return
        from app.services.market_session import session_state
        if session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.youzi import market as youzi_market
        log = logging.getLogger(__name__)
        for kind in ('industry', 'concept'):
            try:
                if now.hour >= 17:
                    # The concept report can first appear after 21:50. Late runs
                    # repair missing archives only, without replacing a good one.
                    from app.youzi.local_panels import sector_fund as archived
                    local = await archived(kind, day)
                    if local.get('status') == 'ready' and local.get('coverage_status') != 'partial':
                        continue
                result = await youzi_market.sector_fund(kind, day, refresh=True)
                if result.get('status') != 'ready':
                    log.warning('柚子%s资金尚未就绪 %s: %s', kind, day, result.get('reason'))
            except Exception as exc:  # noqa: BLE001 — 定时任务不能把调度器带崩
                log.warning('柚子%s资金归档异常 %s (%s)', kind, day, type(exc).__name__)

    async def youzi_fund_live(self):
        from app.youzi import fund_collector
        at = self.clock()
        if fund_collector.in_session(at) and self._elect():
            return await fund_collector.collect(at, self._calendar)

    async def youzi_fund_1min(self):
        """收盘后把当日候选股的 1 分钟资金分时归档（源接口只有当日数据）。"""
        now = self.clock()
        day = now.date().isoformat()
        if now.weekday() >= 5 or not self._elect():
            return
        from app.services.market_session import session_state
        if session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.youzi import service as youzi_service
        log = logging.getLogger(__name__)
        try:
            async with engine.connect() as c:
                rows = (await c.execute(text("""SELECT DISTINCT code FROM wb_paper_signals
                    WHERE trade_date=:d ORDER BY code"""), {'d': day})).scalars().all()
        except Exception as exc:
            log.warning('柚子分钟资金候选读取异常 %s (%s)', day, type(exc).__name__)
            return
        selected = list(dict.fromkeys(c for c in rows if c))
        for start in range(0, len(selected), 20):
            codes = selected[start:start+20]
            try:
                result = await youzi_service.fund_1min(codes)
                if result.get('status') != 'ready' or result.get('archived') is False:
                    log.warning('柚子分钟资金缺口 %s 批次 %s/%s, 收到 %s/%s, 归档 %s',
                                day, start//20+1, (len(selected)+19)//20,
                                len(result.get('codes', [])), len(codes), result.get('archived'))
                if result.get('code') in ('not_configured','expired','invalid_key','access_denied','http_429'):
                    break
            except Exception as exc:
                log.warning('柚子分钟资金批次异常 %s #%s (%s)', day, start//20+1, type(exc).__name__)

    async def youzi_snapshot_slot(self):
        """One APScheduler job, hence no overlapping full-market requests.

        :53 is the regular observation. :08 and :31 protect quote freshness.
        :38 covers the source minute if the earlier slots were suppressed
        because yesterday's or the preceding minute's price was still present.
        :18 gives a missed previous minute one extra live chance within the
        observation deadline. No replay, retimestamping or backfill.
        """
        now = self.clock()
        minute = now.replace(second=0, microsecond=0)
        hm = now.strftime('%H:%M')
        opening = hm in ('09:30', '13:00')
        closing = hm in ('11:30', '15:00')
        if not (opening or closing or '09:30'<hm<'11:30' or '13:00'<hm<'15:00'):
            return
        if now < getattr(self, '_yz_resume', minute):
            return
        regular = now.second >= YOUZI_REGULAR_SECOND
        covered = getattr(self, '_yz_covered', None) == minute
        # Slot starts can be up to five seconds late. Extra polls are strictly
        # disjoint from the opening/closing logic and the ordinary :31 retry.
        rescue = YOUZI_MISSING_SECOND <= now.second <= YOUZI_MISSING_SECOND+5
        sample = YOUZI_SAMPLE_SECOND <= now.second <= YOUZI_SAMPLE_SECOND+5
        if rescue or sample:
            if opening or closing or covered:
                return
            previous = minute - timedelta(minutes=1)
            if rescue:
                if getattr(self, '_yz_covered', None) == previous:
                    return
                # A late quote for the prior minute must arrive before :43,
                # never convert it into coverage for the new minute.
                if getattr(self, '_yz_rescue', None) == minute:
                    return
                self._yz_rescue = minute
            else:
                if getattr(self, '_yz_mid', None) == minute:
                    return
                self._yz_mid = minute
            await self.youzi_market_snapshot(boundary=previous if rescue else minute,
                                             fast=True, extra=True)
            return
        if closing and covered:
            return
        if not regular:
            if not opening and not closing:
                if getattr(self, '_yz_fresh_for', None) == minute:
                    return
            elif covered:
                return
        # For a catch-up poll the preceding minute is still eligible, but
        # never substitute the auction, lunch break or pre-close quotation.
        after = minute if opening or closing else None
        if not regular and after is None:
            # A lagging catch-up must not replace the last good packet with
            # pre-open/lunch quotes (especially at 09:31 and 13:01).
            after = minute - timedelta(minutes=1)
            if now.second >= 31:
                self._yz_mid = minute
        await self.youzi_market_snapshot(boundary=after, fast=not regular or closing)

    async def youzi_market_snapshot(self, *, boundary=None, fast=False, extra=False):
        """同一次收件供全市场检查、分时价格与五分钟样本共用。仅新包写入分钟仓。"""
        now = self.clock()
        day = now.date().isoformat()
        hm = now.strftime('%H:%M')
        if now.weekday() >= 5 or not self._elect():
            return
        if not ('09:30' <= hm < '11:30' or '13:00' <= hm < '15:00'
                or (boundary and hm in ('11:30', '15:00'))):
            return
        from app.services.market_session import session_state
        if session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.youzi import service as youzi_service
        try:
            opts = {'not_before':boundary, 'fast':fast} if fast or boundary else {}
            minute = now.replace(second=0, microsecond=0)
            if extra:
                opts.update(min_live_rows=YOUZI_MIN_COVERAGE,
                            receive_before=minute+timedelta(seconds=43 if boundary<minute else 53))
            result = await youzi_service.realtime_daily_snapshot(day, refresh=True, **opts)
            if result.get('status') != 'ready':
                if result.get('code') in ('http_429', '429', 429):
                    self._yz_resume = self.clock() + timedelta(seconds=60)
                logging.getLogger(__name__).warning('柚子全市场快照未就绪 %s: %s', day, result.get('status'))
            elif result.get('cached') is False:
                from app.services.market_minute_store import write_youzi_snapshot
                try:
                    observed=datetime.fromisoformat(result['fetched_at'])
                    changed=await write_youzi_snapshot(day,result['payload'],observed)
                    if changed:
                        # Wake chart readers after commit without replacing the independent
                        # Liangmai market stream or advancing the vendor timestamps.
                        from app.services.session_hot import hot
                        hot.invalidate(day, (p.get('dm') for p in result['payload']))
                    # A :11 source received at :54 is in the correct minute,
                    # but 92s old at the next :43. Only suppress catch-up if
                    # source times still cover the next regular poll. This is
                    # a scheduler hint, never a freshness label on the data.
                    target = minute + timedelta(minutes=int(now.second >= YOUZI_REGULAR_SECOND))
                    next_poll = target + timedelta(seconds=YOUZI_REGULAR_SECOND)
                    current, durable = _youzi_coverage(result['payload'],observed,minute,next_poll)
                    if current >= YOUZI_MIN_COVERAGE:
                        self._yz_covered = minute
                    elif not (hm in ('09:30','13:00','11:30','15:00') or now.second >= YOUZI_REGULAR_SECOND
                              or getattr(self,'_yz_covered',None)==minute):
                        prior = minute-timedelta(minutes=1)
                        previous, _ = _youzi_coverage(result['payload'],observed,prior,next_poll)
                        if previous >= YOUZI_MIN_COVERAGE:
                            self._yz_covered = prior
                    if durable >= YOUZI_MIN_COVERAGE:
                        self._yz_fresh_for = target
                    logging.getLogger(__name__).info(
                        '柚子分钟写入 %s %s/%s 本分钟 %s 下个常规时点仍在90秒内 %s',
                        observed,changed,len(result['payload']),current,durable)
                except Exception as exc:
                    logging.getLogger(__name__).warning('柚子分钟写入异常 %s (%s)',day,type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 — 定时任务不能把调度器带崩
            logging.getLogger(__name__).warning('柚子全市场快照异常 %s (%s)', day, type(exc).__name__)
        # Replay committed receipts independently of the latest transport status.
        try:
            from .snapshot_curve import refresh
            await refresh(datetime.now(SH))
        except Exception as exc:
            logging.getLogger(__name__).warning('柚子全市场分时索引异常 %s (%s)', day, type(exc).__name__)

    async def recover_monitor(self):
        if self._elect():
            from .market_snapshots import recover_monitor
            await recover_monitor(await self._calendar())

    async def archive_daily_review(self):
        if self._elect():
            from app.services.daily_review import archive
            await archive(self.clock(), await self._calendar())

    async def archive_market_panels(self):
        if self._elect():
            await self.snapshot_jobs.schedule_close(self._calendar)

    async def poll_market_panels(self):
        if self._elect():
            # Recover both the opening auction and the close after a same-day restart.
            await self.snapshot_jobs.schedule_auction(self._calendar)
            await self.snapshot_jobs.schedule_close(self._calendar)
            await self.snapshot_jobs.drain()

    async def index_minute_tape(self):
        # The overview tape must not depend on someone having the page open:
        # the elected collector samples the four indices once per minute in
        # session. Outside the session live_index_points only serves receipts.
        if not self._elect():
            return
        now = self.clock()
        day = now.date().isoformat()
        if not trading_phase(now):
            return
        if session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.services.terminal_evidence import live_index_points, sina_index_backfill
        await live_index_points(day)
        # Public 1m leg fills any minute the realtime batch missed (restart,
        # leader handover, upstream stall). Vendor receipts always win.
        await sina_index_backfill(day)

    async def index_close_merge(self):
        # Server-driven post-close merge: nobody needs to open the overview.
        # The elected collector settles today's native 5m baseline and fills
        # completed-minute holes from the public leg; a settled day costs
        # zero transport. Runs at startup and every 30min after the close.
        if not self._elect():
            return
        now = self.clock()
        day = now.date().isoformat()
        if session_state(day, await self._calendar())['state'] != 'open':
            return
        from app.services.terminal_evidence import ensure_index_fives, sina_index_backfill
        await ensure_index_fives(day)
        await sina_index_backfill(day)

    async def sina_quote_sweep(self):
        # Server-driven full-market public quotes: one hq.sinajs.cn sweep per
        # minute during the session, whether or not a browser is open. Vendor
        # evidence always wins; the receipt only fills missing/stale codes.
        if not self._elect():
            return
        from app.chart_feed.sina_realtime import sweep
        await sweep(self.clock())

    async def sina_minute_fill(self):
        # Public 1m hole fill (candidate pool + leased charts, rate limited per
        # code). Only absent vendor minutes are written; read paths keep vendor
        # rows ahead and never let this leg replace a sampled counter.
        if not self._elect():
            return
        from app.chart_feed import sina_minutes
        await sina_minutes.fill_pool(self.clock())

    async def youzi_minute_fill(self):
        # 柚子 XMIN 1m：同一本地仓的第二条公开补洞腿（batch_id='youzi1m'）。
        # 与新浪腿共用候选池与 ON CONFLICT DO NOTHING：谁先落谁拥有该分钟，
        # 厂商采样永远优先；量纲已是手/元，不再换算。
        if not self._elect():
            return
        from app.chart_feed import youzi_minutes
        await youzi_minutes.fill_pool(self.clock())

    async def fill_history_gap(self):
        # One queue tick may legitimately wait minutes for the history lane.
        # Return immediately so APScheduler does not log a skipped tick every
        # 5s, and keep a single in-process runner.
        if not self._elect() or (self._history_task and not self._history_task.done()):
            return
        self._history_task = asyncio.create_task(self._history_once())

    async def _history_once(self):
        from app.datahub.backfill import run_once
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception('历史补数单轮失败')

    def _elect(self):
        if self._leader is None:
            handle=(self.store.root/'_scheduler.lock').open('a')
            try:
                fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                return False
            self._leader=handle
        return True

    async def watch(self, code, day):
        code,day=check_code(code),day_text(day)
        now=self.clock()
        if day>now.date().isoformat():raise ValueError('日期不能晚于今天')
        session=session_state(day,await self._calendar())['state']
        if session=='closed':
            prior=await asyncio.to_thread(self.control.status,code,day)
            if prior['status'] in ('pending','missing') and not prior['source_time']:
                state={**prior,'status':'closed','reason':'所选日期休市','checked_at':now.isoformat(),
                       'revision':prior['revision']+1}
                await asyncio.to_thread(self.control.save,state,now.timestamp()+86400)
            outcome='closed'
        else:
            added=await asyncio.to_thread(self.control.register,code,day,now.timestamp())
            outcome='queued' if added else 'limited'
            if (added and session=='open' and day==now.date().isoformat() and trading_phase(now)
                    and self.scheduler is not None and self.scheduler.running and not self._task):
                # Wake the existing bounded queue on a click. Never wait for
                # the provider in the HTTP handler or launch a second collector.
                self.scheduler.modify_job('chart-bars',next_run_time=self.clock())
        return dict(code=code,day=day,status=outcome,lease_seconds=LEASE)

    async def snapshot_status(self, code, day):
        state=await asyncio.to_thread(self.control.status,check_code(code),day_text(day))
        if state['status']=='fresh' and state['source_time']:
            due=last_due(self.clock(),state['day'],state['frequency'])
            if due and state['source_time']<due:
                return {**state,'status':'stale','reason':'等待更新的已完成分钟'}
        return state

    async def collect_now(self, code, day):
        code,day=check_code(code),day_text(day)
        if day>self.clock().date().isoformat():raise ValueError('日期不能晚于今天')
        return await self._run(code,day)

    async def _collect(self, code, day):
        # A second process (including a manual collection) never fetches the same symbol/day in parallel.
        locks=self.store.root/'_locks'
        locks.mkdir(exist_ok=True)
        with (locks/(code+'-'+day+'.lock')).open('a') as guard:
            try:
                fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                return await self.snapshot_status(code,day)
            prior=await asyncio.to_thread(self.control.status,code,day)
            now=self.clock()
            if prior['checked_at'] and 0<=(now-datetime.fromisoformat(prior['checked_at'])).total_seconds()<8:
                return await self.snapshot_status(code,day)
            changed=0
            failure=None
            outcome='missing'
            watched = day == now.date().isoformat() and await asyncio.to_thread(
                self.control.leased,code,day,now)
            through = prior.get('repair_until')
            repair = None
            # Only the collection worker takes this path. The read API, SSE
            # and any historical GET never initiate minute requests.
            if (isinstance(self.provider, LiangmaiProvider) and (watched or through)
                    and day==now.date().isoformat() and '09:30'<=now.strftime('%H:%M')<='15:10'
                    and not code.startswith('920')):
                from .watch_minutes import repair as fill_native
                try:
                    repair = await fill_native(self.store,code,day,self.clock,active=watched,
                                               follow=(code,day) in self._automatic,
                                               last_failed=prior.get('last_failed'),
                                               until=datetime.fromisoformat(through) if through else None)
                except Exception as exc:
                    repair = dict(changed=0, failure='分钟补采失败（'+type(exc).__name__+'）',
                                  deferred=None, repair_until=now.isoformat() if watched else through)
            try:
                if repair is not None:
                    changed=repair['changed']
                    failure=repair['failure']
                    outcome='pending' if repair['deferred'] or not failure else 'missing'
                else:
                    # The native BJ adapter retains its own request and validation.
                    from app.liangmai.attempt_budget import watched_chart
                    token=watched_chart.set(True) if watched and trading_phase(now) else None
                    try:
                        batch=await self.provider.get_intraday(code,day)
                    finally:
                        if token is not None:
                            watched_chart.reset(token)
                    if batch.code!=code or batch.frequency not in ('1m','5m') or any(r.get('date')!=day for r in batch.rows):
                        raise ValueError('供应商分钟标识不符')
                    outcome=batch.quality.get('status','missing')
                    if batch.rows:
                        if batch.frequency=='1m' and isinstance(self.provider, LiangmaiProvider):
                            from app.services.merge_sources import publish_native
                            await publish_native(code,day,batch.rows,self.clock())
                        changed=await asyncio.to_thread(self.store.upsert,batch)
                    else:
                        failure={'closed':'休市','calendar_unknown':'交易日历待核验','pending':'等待首根行情'}.get(outcome,'本次未取得可核验的分钟行情')
            except Exception as exc:
                # Provider exceptions may include credentials in the request URL.
                failure='采集失败（'+type(exc).__name__+'）'
            selected=await asyncio.to_thread(self.store.read_intraday,code,day)
            count=len(selected.rows) if selected else 0
            source=max(r['time'] for r in selected.rows) if count else None
            freq=selected.frequency if count else None
            if repair and repair.get('latest') and (not source or repair['latest']>=source):
                source,freq,count=repair['latest'],'1m',repair['observed']
            now=self.clock()
            due=last_due(now,day,freq)
            if count:
                # A failed older window does not invalidate an up-to-date tail.
                stale=bool((failure and not repair) or (due and source<due))
                status='stale' if stale else 'fresh'
                reason=failure or ('源行情尚未更新至 '+due[11:16] if stale else None)
            else:
                status=outcome if outcome in ('pending','closed') else 'missing'
                reason=failure
            failures=prior['failures']+1 if failure and status not in ('pending','closed') else 0
            if repair and repair['deferred']:
                reason=repair['deferred']
                failures=prior['failures']
            daily_status=prior['daily_status']
            finished=day<now.date().isoformat() or now.strftime('%H:%M')>='15:00'
            if finished and count and daily_status!='ready':
                try:
                    daily=await self.provider.get_daily(code,day,day)
                    if daily.code!=code or daily.frequency!='1d' or any(r.get('date')!=day for r in daily.rows):
                        raise ValueError('供应商日线标识不符')
                    if daily.rows:
                        await asyncio.to_thread(self.store.upsert,daily)
                    daily_status='ready' if daily.rows else 'missing'
                except Exception as exc:
                    daily_status='error:'+type(exc).__name__
            state=dict(code=code,day=day,status=status,reason=reason,frequency=freq,source_time=source,
                       checked_at=now.isoformat(),rows=count,failures=failures,daily_status=daily_status)
            if repair:
                state.update({k:repair.get(k) for k in ('repair_until','missing_native','first_gap','deferred','last_failed')})
            different=changed or any(prior[k]!=state[k] for k in ('status','reason','source_time','rows','frequency','daily_status'))
            state['revision']=prior['revision']+int(bool(different))
            delay = (15 if failures == 1 else 30) if failures else 60
            if repair and repair['deferred']:
                delay = max(8,repair['retry'])
            elif repair and repair['repair_until']:
                # A healthy tail must not hide an older hole at lunch or close.
                delay = 30 if failure else 15
            elif finished and status=='fresh' and daily_status=='ready':
                delay=900 if selected and selected.quality.get('missing_times') else 86400
            elif status=='closed':
                delay=86400
            elif day==now.date().isoformat() and '11:30'<=now.strftime('%H:%M')<'13:00' and source and source[11:16]=='11:30':
                delay=max(3,(now.replace(hour=13,minute=0,second=5,microsecond=0)-now).total_seconds())
            if watched and repair and not repair['deferred'] and trading_phase(now) and not finished:
                # Aim for the next publication, not 60 seconds after a slow reply.
                published=now.replace(second=6,microsecond=0)
                if published<=now:
                    published+=timedelta(minutes=1)
                delay=min(delay,max(8,(published-now).total_seconds()))
            await asyncio.to_thread(self.control.save,state,now.timestamp()+delay)
            return state

    async def _dispatch(self, key):
        try:
            await self.collect_now(*key)
        except Exception as exc:
            logging.getLogger(__name__).warning('分时采集任务失败 %s %s (%s)', *key, type(exc).__name__)
        finally:
            self._running.pop(key,None)

    async def tick(self):
        if not self._elect():return
        self._task=asyncio.current_task()
        try:
            now=self.clock()
            day=now.date().isoformat()
            open_day=session_state(day,await self._calendar())['state']=='open'
            # A short grace after the last print also archives held names when the screen is closed.
            hm=now.strftime('%H:%M')
            active=open_day and (trading_phase(now) or '11:30'<=hm<'11:35' or '15:00'<=hm<'15:10')
            auto=await self._universe(day) if active else []
            self._automatic={(code,day) for code in auto}
            due=await asyncio.to_thread(self.control.work,now,auto,open_day and hm>='09:30',
                                        running=tuple(self._running),with_priority=True)
            started=time.monotonic()
            while self._starts and self._starts[0]<=started-60:
                self._starts.popleft()
            # Leave most of the upstream request budget for the paper account, whole-market
            # snapshot and user queries. Per-request pacing and 429 backoff live in the gateway.
            # Never wait for a slow historical chart inside the scheduler tick.
            # Keep a slot and a rolling-minute start for a new viewer, even
            # before the first chart is opened. Total concurrency stays at 2.
            for code,d,watched in due:
                reserve=int(active and not watched)
                if (len(self._running)>=PER_ROUND or len(self._starts)>=MAX_STARTS_PER_MINUTE-reserve
                        or (reserve and any(not live for _,live in self._running.values()))):
                    continue
                key=(code,d)
                self._starts.append(started)
                self._running[key]=(asyncio.create_task(self._dispatch(key)),watched)
        finally:
            self._task=None

    async def warm_periods(self):
        if self._leader is not None:
            await self.period_warmer.poll(self.clock(), await self._calendar())

    def start(self):
        if self.scheduler is not None:return
        self.scheduler=AsyncIOScheduler(timezone=SH)
        from . import fuyao_jobs
        fuyao_jobs.register(self)
        self.scheduler.add_job(self.tick,'interval',seconds=POLL,id='chart-bars',max_instances=1,
                               coalesce=True,misfire_grace_time=POLL,next_run_time=self.clock())
        self.scheduler.add_job(self.warm_periods, 'interval', seconds=60, id='chart-periods', max_instances=1,
                               coalesce=True, misfire_grace_time=30, next_run_time=self.clock()+timedelta(seconds=1))
        self.scheduler.add_job(self.poll_market_panels, 'interval', seconds=1, id='market-panel-backfill',
                               max_instances=1, coalesce=True, misfire_grace_time=5,
                               next_run_time=self.clock()+timedelta(seconds=1))
        self.scheduler.add_job(self.collect_local_panels, 'cron', day_of_week='mon-fri',
                               hour='8-22', minute='*/10', second=34, id='local-panel-receipts',
                               max_instances=1, coalesce=True, misfire_grace_time=30)
        self.scheduler.add_job(self.fill_history_gap, 'interval', seconds=5, id='local-history-gap',
                               max_instances=1, coalesce=True, misfire_grace_time=10)
        # Server-driven index minute tape: one realtime batch per minute for
        # every viewer, whether or not a browser has the overview open.
        self.scheduler.add_job(self.index_minute_tape, 'cron', day_of_week='mon-fri',
                               hour='9-11,13-15', minute='*', second=20, id='index-minute-tape',
                               max_instances=1, coalesce=True, misfire_grace_time=30)
        # Full-market public quote sweep: 7 batches x 800 codes, ~1s of HTTP
        # per minute, zero vendor budget. Offset from the index tape.
        self.scheduler.add_job(self.sina_quote_sweep, 'cron', day_of_week='mon-fri',
                               hour='9-11,13-15', minute='*', second=40, id='sina-quote-sweep',
                               max_instances=1, coalesce=True, misfire_grace_time=30)
        # Public 1m hole fill for the candidate pool and leased charts only.
        # Offset from the quote sweep and the vendor panels; per-code 60s floor.
        self.scheduler.add_job(self.sina_minute_fill, 'cron', day_of_week='mon-fri',
                               hour='9-15', minute='*', second=15, id='sina-minute-fill',
                               max_instances=1, coalesce=True, misfire_grace_time=30)
        # 柚子 XMIN 第二补洞腿：错开新浪腿 30 秒，同一候选池，同一本地仓。
        # 月租套餐不按次计费，但仍限 <=60 码/分钟、每股 60s 下限。
        self.scheduler.add_job(self.youzi_minute_fill, 'cron', day_of_week='mon-fri',
                               hour='9-15', minute='*', second=45, id='youzi-minute-fill',
                               max_instances=1, coalesce=True, misfire_grace_time=30)
        # Post-close automatic pull+merge: restart recovery and late holes are
        # filled without any viewer. One attempt at 15:05, then every 30min
        # until 18:05; a complete tape settles and costs no further transport.
        self.scheduler.add_job(self.index_close_merge, 'cron', day_of_week='mon-fri',
                               hour='15-18', minute='5,35', second=30, id='index-close-merge',
                               max_instances=1, coalesce=True, misfire_grace_time=300,
                               next_run_time=self.clock()+timedelta(seconds=30))
        for name,job_id,second in [('mood-snapshot','intraday-mood',1),('capital-flow','intraday-flow',4),
                                   ('intraday-monitor','intraday-monitor',7)]:
            self.scheduler.add_job(self.intraday_market_panel,'cron',args=[name],day_of_week='mon-fri',
                                   hour='9-11,13-14',minute='*',second=second,id=job_id,
                                   max_instances=1,coalesce=True,misfire_grace_time=15)
        # No weekday restriction: Friday's delayed native boards may first
        # appear on Saturday. A complete local archive costs zero gateway calls.
        self.scheduler.add_job(self.recover_monitor, 'cron', hour=8, minute=35,
                               id='monitor-late-close', max_instances=1,
                               coalesce=True, misfire_grace_time=600)
        self.scheduler.add_job(self.archive_market_panels, 'cron', day_of_week='mon-fri', hour=15,
                               minute=35, id='market-panel-close', max_instances=1,
                               coalesce=True, misfire_grace_time=300)
        for hour, minute in ((9, 27), (15, 55)):
            self.scheduler.add_job(self.archive_auction_members, 'cron', day_of_week='mon-fri',
                                   hour=hour, minute=minute, id=f'auction-members-{hour:02d}{minute:02d}',
                                   max_instances=1, coalesce=True, misfire_grace_time=30)
        # 柚子全市场 09:25 竞价快照：09:25:10 后才发布，09:26 采一次按日归档。
        self.scheduler.add_job(self.youzi_auction, 'cron', day_of_week='mon-fri',
                               hour=9, minute=26, second=20, id='youzi-auction-snapshot',
                               max_instances=1, coalesce=True, misfire_grace_time=120)
        # 柚子全市场日K（带涨跌停价/复权因子）：盘后约 15:50 更新，16:30/17:30/18:30 各试一次，
        # 采到当日才算成功，未发布时返回 empty 不归档昨日。
        for hour in (16, 17, 18):
            self.scheduler.add_job(self.youzi_market_daily, 'cron', day_of_week='mon-fri',
                                   hour=hour, minute=30, second=10, id=f'youzi-market-daily-{hour:02d}30',
                                   max_instances=1, coalesce=True, misfire_grace_time=180)
        # 柚子全市场日级资金（主力/超大/大/中/小单净额）：只有当日快照，收盘后归档按日留存；
        # 16:32/17:32/18:32 各写一次（同键覆盖，取最后一次）。
        for hour in (16, 17, 18):
            self.scheduler.add_job(self.youzi_fund_daily, 'cron', day_of_week='mon-fri',
                                   hour=hour, minute=32, second=10, id=f'youzi-fund-daily-{hour:02d}32',
                                   max_instances=1, coalesce=True, misfire_grace_time=180)
        # :53 常规采样；覆盖不足或下一轮前将过期才用 :08、:31 补采。
        # 始终按实际源时间归桶，补采不重写源时间或收件时间。
        # 独立写入，按逐股源时间与量脉去重，证据为 market_snapshot_youzi。
        self.scheduler.add_job(self.youzi_snapshot_slot, 'cron', day_of_week='mon-fri',
                               hour='9-11,13-15', minute='*',
                               second=f'8,{YOUZI_MISSING_SECOND},31,{YOUZI_SAMPLE_SECOND},{YOUZI_REGULAR_SECOND}',
                               id='youzi-market-snapshot',
                               max_instances=1, coalesce=True, misfire_grace_time=5)
        # 柚子板块资金（同花顺行业/概念，日级）：源接口只保留最新一个已发布交易日，
        # 15:25/16:05/16:35 核验，17:35、18:35、22:10 只补缺。
        for hour, minute in ((15, 25), (16, 5), (16, 35), (17, 35), (18, 35), (22, 10)):
            self.scheduler.add_job(self.youzi_sector_fund, 'cron', day_of_week='mon-fri',
                                   hour=hour, minute=minute, second=15,
                                   id=f'youzi-sector-fund-{hour:02d}{minute:02d}',
                                   max_instances=1, coalesce=True, misfire_grace_time=180)
        self.scheduler.add_job(self.youzi_fund_live, 'cron', day_of_week='mon-fri',
                               hour='9-11,13-15', minute='*', second=8, id='youzi-fund-live',
                               max_instances=1, coalesce=True, misfire_grace_time=15)
        # 柚子 1 分钟资金（源接口只有当日）：收盘后按当日候选名单归档。
        for hour, minute in ((15, 35), (17, 35)):
            self.scheduler.add_job(self.youzi_fund_1min, 'cron', day_of_week='mon-fri',
                                   hour=hour, minute=minute, second=25,
                                   id=f'youzi-fund-1min-{hour:02d}{minute:02d}',
                                   max_instances=1, coalesce=True, misfire_grace_time=180)
        # Separate reports preserve what was available after selection and
        # after the late disclosures / data-quality report respectively.
        for hour, minute in ((17, 50), (23, 55)):
            self.scheduler.add_job(self.archive_daily_review, 'cron', day_of_week='mon-fri',
                                   hour=hour, minute=minute, id=f'daily-review-{hour:02d}{minute:02d}',
                                   max_instances=1, coalesce=True, misfire_grace_time=240)
        self.scheduler.start()
        self._panel_loop=asyncio.get_event_loop()

    async def stop(self):
        self._panel_loop=None
        if self.scheduler is not None:
            self.scheduler.shutdown(wait=False)
            self.scheduler=None
            await asyncio.sleep(0)
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()
            await asyncio.gather(self._task,return_exceptions=True)
        if self._history_task and not self._history_task.done():
            self._history_task.cancel()
            await asyncio.gather(self._history_task,return_exceptions=True)
        self._history_task=None
        tasks=[task for task,_ in self._running.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        self._running.clear()
        if self._snapshot_jobs is not None:
            await self._snapshot_jobs.stop()
        await self.period_warmer.close()
        await self._run.close()
        await self._universe.close()
        await self._calendar.close()
        if self._leader is not None:
            self._leader.close()
            self._leader=None

    async def status(self):
        now=self.clock()
        summary=await asyncio.to_thread(self.control.summary,now.timestamp())
        gateway=liangmai.get_status()
        meter=liangmai._attempt_budget
        used=None
        if meter.path is not None and meter.path.is_file():
            try:
                used=(await asyncio.to_thread(meter.capacity,now))['total_used']
            except (OSError,sqlite3.Error):
                pass
        return {**summary,'scheduler':'APScheduler','running':bool(self.scheduler and self.scheduler.running),
                'leader':self._leader is not None,'interval_seconds':POLL,'lease_seconds':LEASE,'max_watch':MAX_WATCH,
                'cache':self._run.cache_info(),'gateway':{k:gateway[k] for k in ('remoteCalls','cacheHits','coalesced','retryAfterSeconds')},
                'limits':{'automatic_codes':AUTO_LIMIT,'symbols_per_round':PER_ROUND,'min_refresh_seconds':60,'symbol_starts_per_minute':MAX_STARTS_PER_MINUTE,
                          'safe_requests_per_minute':meter.safe_rate,
                          'realtime_peak_per_minute':meter.minute_limit,'minute':now.strftime('%H:%M'),
                          'current_minute_requests':used}}


_instance=None

def instance():
    global _instance
    if _instance is None:
        _instance=Collector()
    return _instance

def start():
    instance().start()

async def stop():
    global _instance
    if _instance is not None:
        await _instance.stop()
        _instance=None

async def collect_now(code,day):
    return await instance().collect_now(code,day)

async def watch(code,day):
    return await instance().watch(code,day)

async def queue_chart_gap(code,day):
    service=instance()
    return await asyncio.to_thread(service.control.queue_chart_gap,check_code(code),check_day(day),
                                   service.clock().timestamp())


def warm_watch(code,day):
    instance().period_warmer.enqueue(code, day, WATCH_PERIODS, priority=0)

async def snapshot_status(code,day):
    return await instance().snapshot_status(code,day)

async def feed_status():
    return await instance().status()
