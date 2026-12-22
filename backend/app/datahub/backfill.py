"""Single queue consumer and a concurrent, quota-bound lane for direct history imports."""
import asyncio
from datetime import datetime, timedelta
from time import monotonic
import fcntl
import json
import logging
import re
from pathlib import Path
import os
from app.liangmai.bucket import history_lane, daily_history_active

from sqlalchemy import text
from app.liangmai.client import liangmai
from app.liangmai.contracts import prepare
from app.services.data_evidence import SH
from . import service

log = logging.getLogger(__name__)
# Queue election is a host-local flock, not a database transaction. A gateway
# call can park for the whole history lane window (interactive traffic wins);
# holding an advisory xact lock across that await pinned one connection
# idle-in-transaction for hours and blocked every later tick.
LOCK_FILE = 'datahub-history.lock'
COOLDOWN = 300
MAX_BACKOFF = 3600


def _lock_path():
    root = os.environ.get('GUANMAI_STATE')
    base = Path(root) if root else Path.home()/'.local/share/guanmai/postgres'
    return base/LOCK_FILE


# Only this exact legacy marker is recoverable. In particular NULL alone can mean
# a permanent error, an archive-only feed, or an intentionally exhausted job.
BUDGET_REASON = '当日该股票已达到两次精确补采上限，保留实际缺口'
_recover_after = monotonic() + 60
_PARKED = """dataset='kline_history' AND backfillable AND next_retry IS NULL
             AND reason=:budget AND key=:key AND last_try=:seen"""


def _now():
    return datetime.now(SH)


def _recovery_window(now):
    # Leave the live session and the three close-minute checks uninterrupted.
    return now.weekday() < 5 and '16:35' <= now.strftime('%H:%M') < '23:30'


def _debit_exact(params, recovery_day):
    """Share two wire attempts per code and actual Shanghai day across all anchors.

    period_sources retains its original, immutable two registered *target* slots.
    This ledger counts physical attempts, including normal exact requests, so a
    backlog spanning several anchors cannot multiply the allowance after restart.
    """
    from app.chart_feed.models import check_code
    from app.chart_feed.period_store import PeriodStore, _replacement
    from app.chart_feed.store import _write_lock
    code = check_code(params['full_code'].split('.')[0])
    path = PeriodStore().root / code / '5m' / '.exact-requests.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    with _write_lock(path.with_suffix('.lock')):
        now = _now()
        day = now.date().isoformat()
        if recovery_day and (day != recovery_day or not _recovery_window(now)):
            return False
        try:
            prior = json.loads(path.read_bytes())
        except FileNotFoundError:
            prior = {'day': day, 'count': 0}
        if prior['day'] > day:
            return False
        count = prior['count'] if prior['day'] == day else 0
        if type(count) is not int or not 0 <= count < 2:
            return False
        with _replacement(path) as stream:
            stream.write(json.dumps({'day': day, 'count': count + 1}).encode())
        return True


def _confirmed_trading(code, day):
    """An absent or suspended daily bar cannot justify an upstream intraday repair."""
    from app.chart_feed.local_daily import _unified
    from app.liangmai.parsing import number
    cutoff = (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
    revision, meta = _unified(code, cutoff)
    if not revision or any(day in meta.get(k, ()) for k in ('suspended','pre_listing','pending_listing')):
        return False
    candle = revision[0][-1]
    return (candle['t'] == day and number(candle.get('sf')) == 0
            and (number(candle.get('c')) or 0) > 0 and (number(candle.get('v')) or 0) > 0)


def _exact_key(key):
    from app.services import period_sources as periods
    try:
        day, params = json.loads(key)
        if not isinstance(params, dict) or not periods.gap_request('kline_history', params):
            return None
        r = service.resource('kline_history', day, params)
        stamp = datetime.strptime(params['st'], '%Y%m%d%H%M%S').replace(tzinfo=SH)
        code = params['full_code'].split('.')[0]
        if (key == r.key and stamp.date().isoformat() == day and stamp.second == 0
                and stamp.strftime('%H:%M') in periods.hour_chart.FIVE
                and re.fullmatch(r'(?:00|30|60|68)\d{4}',code)):
            symbol = code + ('.SH' if code.startswith('6') else '.SZ')
            if params['full_code'] in (code, symbol):
                return code, stamp
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


async def _recover_budget():
    """Only the elected, idle consumer can take one parked key per minute."""
    global _recover_after
    now = _now()
    if not _recovery_window(now) or monotonic() < _recover_after:
        return None
    _recover_after = monotonic() + 60
    from app.services import market_session, period_sources as periods
    today = now.date().isoformat()
    calendar = await market_session.stored_calendar()
    if market_session.session_state(today, calendar)['state'] != 'open':
        return None
    async with service.engine.connect() as db:
        rows = (await db.execute(text("""SELECT dataset,key,last_try FROM data_gaps
            WHERE dataset='kline_history' AND backfillable AND reason=:budget
              AND next_retry IS NULL AND last_try < :midnight
            ORDER BY last_try,key"""), dict(budget=BUDGET_REASON,
                midnight=now.replace(hour=0,minute=0,second=0,microsecond=0)))).mappings().all()
        # Filter invalid keys *before* taking the one-job limit. Do not let
        # old test codes at the head of the queue starve real missing bars.
        eligible = []
        dates = set(calendar)
        for row in rows:
            spec = _exact_key(row['key'])
            if spec:
                code, stamp = spec
                day = stamp.date().isoformat()
                if day in dates and day < today and stamp.weekday() < 5:
                    eligible.append((row,code,day,stamp))
        if not eligible:
            return None
        # Require the exact archived roster, never a current/prior substitute.
        roster = set((await db.execute(text("""SELECT trade_date, left(stock->>'dm',6)
            FROM wb_evidence CROSS JOIN LATERAL jsonb_array_elements(
              CASE WHEN jsonb_typeof(payload)='array' THEN payload ELSE '[]'::jsonb END) stock
            WHERE api='basic_stock_list' AND status='ready'
              AND trade_date = ANY(CAST(:dates AS text[]))
              AND (stock->>'dm') = ANY(CAST(:symbols AS text[]))"""),
              dict(dates=list({d for _,_,d,_ in eligible}),
                   symbols=list({c+('.SH' if c.startswith('6') else '.SZ') for _,c,_,_ in eligible})))).all())
    for row, code, day, stamp in eligible:
        if (day,code) not in roster:
            continue
        if not await asyncio.to_thread(_confirmed_trading,code,day):
            roster.discard((day,code))
            continue
        # Same local sources as the chart, no samples, no registration and no HTTP.
        body = await periods._five_day(code, day, stamp.replace(hour=15,minute=0), now, live=False)
        target = stamp.strftime('%Y-%m-%d %H:%M:%S')
        if any(bar['t'] == target and bar.get('quality') != 'gappy' for bar in body['items']):
            missing = False
        elif target in body['gaps']['missing_times']:
            # The claim remains parked across crashes and is not eligible again
            # until another confirmed trading day. No mass wake-up or second queue.
            missing = True
        else:
            continue
        sql = ('UPDATE data_gaps SET last_try=:now WHERE ' if missing else 'DELETE FROM data_gaps WHERE ') + _PARKED
        async with service.engine.begin() as db:
            result = await db.execute(text(sql), dict(key=row['key'],seen=row['last_try'],
                budget=BUDGET_REASON,now=now))
        if result.rowcount and missing:
            return dict(row, delay=0, recovery_day=today, last_try=now)
        return None
    return None


async def _single_attempt(dataset, params, *, recovery_day=None):
    if dataset=='kline_vip_history' and params.get('interval')=='1' and 'lt' not in params and params.get('st') and params.get('et'):
        from app.liangmai.minute_windows import fetch_window
        async def chunk(api,wire,ttl):
            return await _single_attempt(api,wire)
        return await fetch_window(params,chunk)
    from app.services.period_sources import gap_request, reserve_attempt
    exact_gap=gap_request(dataset,params)
    if exact_gap and ((not recovery_day and not await reserve_attempt(params))
                      or not await asyncio.to_thread(_debit_exact, params, recovery_day)):
        return {'ok':False,'code':'chart_gap_budget','_meta':{'remoteCalls':0}}

    def mark():
        if exact_gap or dataset=='kline_vip_history' and str(params.get('interval'))=='1' and params.get('cq','n')=='n':
            from app.chart_feed.period_cache import record_minute_attempt
            record_minute_attempt()

    lane = 'daily' if params.get('interval')=='d' else 'historical'
    marker = history_lane.set(lane)
    try:
        # One HTTP attempt, still debited from the live gateway's existing shared token bucket.
        return await asyncio.wait_for(liangmai.chart_request(dataset,params,timeout=30,on_attempt=mark),65)
    finally:
        history_lane.reset(marker)


async def fetch_history(dataset, params):
    """Nightly import entry. Returns a regular gateway result. No second client or retry loop."""
    # The dated BJ daily importer shares the history lock, rate limiter and
    # durable receipts. The public archive-only policy for this feed is separate.
    bj_daily = (dataset == 'market_bj_kline' and params.get('interval') == 'd'
                and params.get('cq') == 'f' and str(params.get('full_code', '')).endswith('.BJ')
                and params.get('st') and params.get('et'))
    start, end = str(params.get('st','')), str(params.get('et',''))
    native_five = (dataset == 'kline_history' and str(params.get('interval')) == '5'
                   and params.get('cq') == 'n' and params.get('lt') == 48
                   and re.fullmatch(r'\d{8}093000',start) and end == start[:8]+'150000')
    if dataset not in service.HISTORY and not (bj_daily or native_five):
        raise ValueError('该接口不支持后台历史回补')
    _,wire = prepare(dataset,params)
    # The periodic gap worker owns a single queue lock. Direct imports instead
    # share actual wire slots and are never parked behind a database transaction.
    if wire.get('interval')!='d':
        waited = 0
        while daily_history_active():
            if waited and waited % 60 == 0:
                log.info('历史补数等待当日导入窗口结束 waited=%ss', waited)
            await asyncio.sleep(1)
            waited += 1
    while True:
        reply = await _single_attempt(dataset,wire)
        if reply.get('_meta',{}).get('budgetScope') != 'opening_realtime':
            return reply
        # No HTTP attempt took place. Keep both the slot and the retry budget
        # available and let the original import continue after opening.
        await asyncio.sleep(max(1,reply['_meta']['retryAfterSeconds']))


async def _claim(target):
    where = "AND dataset=:dataset AND key=:key" if target else ""
    params = {'allow':sorted(service.HISTORY),'cooldown':COOLDOWN}
    if target:
        params.update(dataset=target.name,key=target.key)
    async with service.engine.begin() as conn:
        return (await conn.execute(text(f"""WITH job AS (
              SELECT dataset,key,EXTRACT(EPOCH FROM (next_retry-last_try)) AS delay
              FROM data_gaps WHERE backfillable AND dataset=ANY(:allow) AND next_retry<=now()
              {where} ORDER BY next_retry,first_seen,dataset,key LIMIT 1 FOR UPDATE SKIP LOCKED)
            UPDATE data_gaps g SET last_try=clock_timestamp(),
              next_retry=clock_timestamp()+:cooldown * interval '1 second'
            FROM job WHERE (g.dataset,g.key)=(job.dataset,job.key)
            RETURNING g.dataset,g.key,job.delay"""),params)).mappings().first()


async def _finish(row, reason=None, retry_after=0):
    bind = dict(dataset=row['dataset'],key=row['key'])
    async with service.engine.begin() as conn:
        if row.get('recovery_day'):
            if reason is None:
                await conn.execute(text('DELETE FROM data_gaps WHERE ' + _PARKED),
                                   dict(bind, budget=BUDGET_REASON, seen=row['last_try']))
            else:
                # Retryable failures stay parked until a later session.
                log.warning('精确补采未完成 reason=%s', reason)
            return
        if reason is None:
            await conn.execute(text("DELETE FROM data_gaps WHERE dataset=:dataset AND key=:key"),bind)
        else:
            prior = max(0,float(row['delay'] or 0))
            delay = max(min(MAX_BACKOFF,max(COOLDOWN,round(prior*2))),retry_after)
            await conn.execute(text("""UPDATE data_gaps SET reason=:reason,
                   next_retry=clock_timestamp()+:delay * interval '1 second'
                   WHERE dataset=:dataset AND key=:key"""),dict(**bind,reason=reason,delay=float(delay)))


async def _publish(r, data):
    from app.services.period_sources import gap_request,publish_five
    if gap_request(r.name,r.params):
        await publish_five(r,data)
    elif r.name=='kline_vip_history' and r.params.get('interval')=='1' and r.params.get('cq')=='n':
        from app.chart_feed.local_minutes import publish_history
        await publish_history(r.name,r.day,r.params,data)


def _safe_code(code):
    return str(code) if re.fullmatch(r'[a-zA-Z\d_]{1,35}',str(code)) else 'upstream_error'


async def _process(row):
    retry_after = 0
    try:
        day,params = json.loads(row['key'])
        r = service.resource(row['dataset'],day,params)
        if r.key != row['key']:
            raise ValueError('数据集键不一致')
        found = await service._archived(r)
        cached = await asyncio.to_thread(service._read_cache,r)
        from app.services.period_sources import gap_request
        needs_publish = gap_request(r.name,r.params) or r.name=='kline_vip_history' and r.params.get('interval')=='1' and r.params.get('cq')=='n'
        if found:
            data = found['data']
            stamp = found['observed_at']
        elif cached and cached['state'] in ('ready','pending_publish'):
            data,stamp = cached['data'],cached['observed_at']
        else:
            if row.get('recovery_day'):
                result = await _single_attempt(r.name,r.params,recovery_day=row['recovery_day'])
            else:
                result = await _single_attempt(r.name,r.params)
            code = _safe_code(result.get('code'))
            denied = gap_request(r.name,r.params) and not result.get('ok') and (
                re.fullmatch(r'4[0-9]{2}',code) or code in ('60036','token_missing','permission_denied'))
            if code == 'chart_gap_budget' or denied:
                reason = '上游读取失败：'+code if denied else BUDGET_REASON
                where = _PARKED if row.get('recovery_day') else 'dataset=:dataset AND key=:key AND backfillable'
                async with service.engine.begin() as conn:
                    await conn.execute(text('UPDATE data_gaps SET next_retry=NULL, reason=:reason WHERE '+where),
                        dict(dataset=r.name,key=r.key,reason=reason,budget=BUDGET_REASON,seen=row.get('last_try')))
                return dict(status='gappy',dataset=r.name)
            if not result.get('ok'):
                retry_after = min(86400,max(0,float(result.get('_meta',{}).get('retryAfterSeconds') or 0)))
                reason = '上游读取失败：'+_safe_code(result.get('code'))
                await _finish(row,reason,retry_after)
                return dict(status='retry',dataset=r.name,reason=reason)
            stamp = datetime.now(SH).isoformat()
            data = await asyncio.to_thread(service.verified,r,result.get('data'),stamp)
            if not data:
                await _finish(row,'返回数据为空或与股票、日期、字段不匹配')
                return dict(status='retry',dataset=r.name,reason='无可核验数据')
            await asyncio.to_thread(service.write_cache,r,data,'pending_publish' if needs_publish else 'ready',stamp)
        # Resume local publication from staged data after disk failures or process exits.
        # A proven incomplete response stays partial and can be replaced after backoff.
        if needs_publish:
            try:
                await _publish(r,data)
            except service.IncompleteHistory:
                await asyncio.to_thread(service.write_cache,r,data,'partial',stamp)
                await _finish(row,'已归档可核验部分，原始行情仍有缺口')
                return dict(status='partial',dataset=r.name)
            await asyncio.to_thread(service.write_cache,r,data,'ready',stamp)
    except Exception as exc:
        # Upstream error strings can contain credentialed URLs. Persist only a class/code.
        reason = '数据核验或归档未完成：'+type(exc).__name__
        await _finish(row,reason,retry_after)
        log.warning('历史补数未完成 dataset=%s reason=%s',row['dataset'],reason)
        return dict(status='retry',dataset=row['dataset'],reason=reason)
    await _finish(row)
    return dict(status='ready',dataset=r.name,day=r.day)


async def run_once(*, target=None):
    """Existing scheduler calls this once per tick. Never launches another collector."""
    if daily_history_active():
        return {'status':'busy','reason':'daily_history_window'}
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # One consumer per host. The flock dies with the process and is released as
    # soon as this tick ends; no transaction spans the gateway call.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, 'w') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status':'busy'}
        try:
            row = await _claim(target)
            if row is None and target is None:
                row = await _recover_budget()
            if row is None:
                return {'status':'idle'}
            return await _process(row)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
