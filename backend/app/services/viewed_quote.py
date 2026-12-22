"""Display-only market quotes for the currently viewed security."""
import asyncio
from collections import OrderedDict
from datetime import datetime
import logging
import math
import re
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.liangmai.attempt_budget import watched_chart
import time

from app.liangmai.client import liangmai
from app.liangmai.parsing import number, snapshot_records
from app.services.data_evidence import SH, quote_time
from app.services.market_session import session_state, stored_calendar

POLL = 10
_cache = OrderedDict()
_chart_cache = OrderedDict()
_inflight = {}
_view_batches = {}
_single_recent = OrderedDict()
_single_next = 0.0
_calendar = None
_loop = None
_backoff_until = 0.0
_panel_cooldown = OrderedDict()
LOGGER = logging.getLogger(__name__)


def session(day, now, trading_day):
    if day != now.date().isoformat():
        return 'historical'
    if trading_day != 'open':
        return 'closed' if trading_day == 'closed' else 'unknown'
    hm = now.strftime('%H:%M')
    if '09:15' <= hm < '09:25':
        return 'auction'
    if '09:30' <= hm < '11:30' or '13:00' <= hm < '15:00':
        return 'trading'
    if '11:30' <= hm < '13:00':
        return 'break'
    return 'preopen' if hm < '09:30' else 'closed'


async def trading_day(day):
    global _calendar
    if _calendar and _calendar[0] == day and time.monotonic() < _calendar[1]:
        return _calendar[2]
    sessions = await stored_calendar()
    state = session_state(day,sessions)['state']
    previous = max((d for d in sessions if d < day),default=None) if state == 'open' else None
    info = (state,previous)
    _calendar = (day,time.monotonic()+60,info)
    return info


def poll_delay(phase,now):
    if phase == 'break':
        start = now.replace(hour=13,minute=0,second=0,microsecond=0)
    elif phase == 'preopen':
        minute = 15 if now.strftime('%H:%M') < '09:15' else 30
        start = now.replace(hour=9,minute=minute,second=0,microsecond=0)
    else:
        return {'auction':POLL,'trading':POLL,'unknown':60,'historical':3600}.get(phase,300)
    return max(1,math.ceil((start-now).total_seconds()))


def normalized(row, now, code):
    stamp = quote_time(row.get('t'))
    price, base = number(row.get('p')), number(row.get('yc'))
    if (row.get('code') != code or not stamp or stamp.date() != now.date() or stamp > now
            or price is None or price <= 0 or base is None or base <= 0):
        return None
    opening, high, low = (number(row.get(k)) for k in ('o','h','l'))
    if not (opening and low and high and 0 < low <= min(opening,price) <= max(opening,price) <= high):
        opening = high = low = None
    return dict(price=price,prev_close=base,pct=round((price/base-1)*100,4),quote_at=stamp.isoformat(),
                open=opening,high=high,low=low,source='market_quote_multi')


async def archive(rows):
    if rows:
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO wb_quote_observations
                (code,trade_date,quote_at,observed_at,price,prev_close,pct,day_open,day_high,day_low,source)
                VALUES (:code,:day,:stamp,:seen,:price,:prev_close,:pct,:open,:high,:low,:source)
                ON CONFLICT(code,quote_at) DO NOTHING"""),rows)


def timely_stamp(stamp,seen):
    return (0 <= (seen-stamp).total_seconds() <= 2*POLL and
            session(seen.date().isoformat(),stamp,'open') in ('trading','auction'))


def update_backoff(result):
    """Honour only this receipt's own deadline.

    A single-symbol quote is not part of the full-market round, so the
    snapshot circuit and the shared gateway bucket must never silence it:
    one provider 429 on any other endpoint would otherwise blank the chart
    for the whole pause. snapshot_cooldown is the client's local refusal to
    send a snapshot, not a vendor instruction, and carries no wait time."""
    global _backoff_until
    meta=result.get('_meta') or {}
    errors={str(code) for code in [result.get('code'),*(meta.get('batchErrors') or [])]}
    delay=number(meta.get('retryAfterSeconds')) or 0
    if '429' in errors:
        delay=max(delay,POLL)
    if delay>0:
        _backoff_until=max(_backoff_until,time.monotonic()+min(3600,math.ceil(delay)))
    return not errors.isdisjoint({'401','403','429','60036','token_missing'})


async def single_fallback(day, codes, latest, seen):
    """Spend at most one extra slot per poll across viewers and the account quote collector."""
    global _single_next
    current=time.monotonic()
    if current<max(_single_next,_backoff_until) or session(day,seen,'open')!='trading':
        return None
    candidates=[]
    for code in codes:
        previous=_cache.get((day,code),{}).get('quote')
        quotes=[q for q in (latest.get(code),previous) if q]
        if any(q['open'] is not None and timely_stamp(quote_time(q['quote_at']),seen) for q in quotes):
            continue
        last_attempt=_single_recent.get((day,code),float('-inf'))
        if current-last_attempt>=3*POLL:
            candidates.append((last_attempt,code,max((q['quote_at'] for q in quotes),default='')))
    if not candidates:return None
    _,code,old_stamp=min(candidates)
    _single_next=current+POLL
    _single_recent[(day,code)]=current
    _single_recent.move_to_end((day,code))
    while len(_single_recent)>128:_single_recent.popitem(last=False)
    try:
        reply=await asyncio.wait_for(liangmai.call('market_quote',{'ts_code':code},ttl=0),timeout=3)
    except (TimeoutError,OSError):
        return None
    received=datetime.now(SH)
    update_backoff(reply)
    row=reply.get('data')
    if not reply.get('ok') or not isinstance(row,dict) or session(day,received,'open')!='trading':
        return None
    # market_quote is a single-symbol response. It normally omits the symbol.
    for field in ('code','ts_code','dm','symbol','full_code'):
        if field in row and str(row[field]).split('.')[0]!=code:
            return None
    candidate=normalized({**row,'code':code},received,code)
    if not candidate or candidate['open'] is None or candidate['quote_at']<=old_stamp:
        return None
    stamp=quote_time(candidate['quote_at'])
    if not timely_stamp(stamp,received) or session(day,stamp,'open')!='trading':
        return None
    if row.get('pc') is not None and (number(row['pc']) is None or abs(candidate['pct']-number(row['pc']))>.05):
        return None
    candidate['source']='market_quote'
    return code,candidate,received


async def refresh(day,codes,started):
    try:
        try:
            result = await liangmai.call('market_quote_multi',{'stock_codes':','.join(codes)},ttl=0)
        except (TimeoutError,OSError):
            result = {'ok':False,'code':'transport_error'}
        blocked = update_backoff(result)
        seen = datetime.now(SH)
        latest = {}
        if day == seen.date().isoformat() and (result.get('ok') or result.get('code')=='partial_data'):
            for row in snapshot_records(result.get('data')):
                code = row['code']
                if code in codes:
                    quote = normalized(row,seen,code)
                    if quote and (code not in latest or quote['quote_at']>latest[code]['quote_at']):
                        latest[code] = quote

        fallback=None if blocked else await single_fallback(day,codes,latest,seen)
        if fallback:
            code,quote,_=fallback
            latest[code]=quote

        rows = []
        for code in codes:
            received=fallback[2] if fallback and code==fallback[0] else seen
            key = (day,code)
            previous = _cache.get(key,{}).get('quote')
            quote = latest.get(code)
            ok = bool(quote and (not previous or quote['quote_at'] >= previous['quote_at']))
            if ok:
                stamp = quote_time(quote['quote_at'])
                # A request started in continuous trading can finish at the closing print.
                boundary = stamp.strftime('%H:%M:%S') in ('11:30:00','15:00:00')
                if timely_stamp(stamp,received) or (boundary and 0 <= (received-stamp).total_seconds() <= 2*POLL):
                    rows.append(dict(**quote,code=code,day=received.date(),stamp=stamp,seen=received))
            _cache[key] = dict(quote=quote if ok else previous,ok=ok,next_at=max(started+POLL,_backoff_until))
            _cache.move_to_end(key)
        while len(_cache) > 128:
            _cache.popitem(last=False)
        try:
            await archive(rows)
        except SQLAlchemyError as exc:
            LOGGER.error('Could not archive quote observations (%s)',type(exc).__name__)
    finally:
        for code in codes:
            _inflight.pop((day,code),None)


def start_refresh(day,codes,started):
    task = asyncio.create_task(refresh(day,codes,started))
    for code in codes:
        _inflight[(day,code)] = task
    return task


def request_view(day, code):
    """Share one multi-quote request for a burst of clicks, up to 20 symbols."""
    async def flush(codes):
        try:
            await asyncio.sleep(.02)
            if _view_batches.get(day) is codes:
                _view_batches.pop(day)
            now = datetime.now(SH)
            if (session(day,now,'open') not in ('auction','trading') or
                    time.monotonic() < _backoff_until):
                return
            token = watched_chart.set(True)
            try:
                await refresh(day,codes,time.monotonic())
            finally:
                watched_chart.reset(token)
        finally:
            if _view_batches.get(day) is codes:
                _view_batches.pop(day)
            for symbol in codes:
                if _inflight.get((day,symbol)) is asyncio.current_task():
                    _inflight.pop((day,symbol),None)

    pending=_view_batches.get(day)
    if pending and len(pending)<20:
        task=_inflight[(day,pending[0])]
        pending.append(code)
    else:
        _view_batches[day]=pending=[code]
        task=asyncio.create_task(flush(pending))
        task.add_done_callback(_refresh_finished)
    _inflight[(day,code)]=task
    return task


def tracked_codes(positions,orders,day):
    held = [p.get('code') for p in positions if not p.get('closed_at') and (p.get('shares') or 0)>0]
    traded = [o.get('code') for o in reversed(orders) if str(o.get('at',''))[:10]==day]
    return list(dict.fromkeys(c for c in held+traded if isinstance(c,str) and re.fullmatch(r'[0-9]{6}',c)))[:20]


async def collect():
    now = datetime.now(SH)
    day = now.date().isoformat()
    calendar_state,_ = await trading_day(day)
    phase = session(day,now,calendar_state)
    if phase not in ('auction','trading'):
        return poll_delay(phase,now)
    if _backoff_until > time.monotonic():
        return max(POLL,_backoff_until-time.monotonic())
    async with engine.connect() as conn:
        data = (await conn.execute(text("""SELECT state->'positions' AS positions,state->'orders' AS orders
            FROM wb_sim_account WHERE id=1"""))).mappings().first()
    codes = tracked_codes(data['positions'],data['orders'],day) if data else []
    started = time.monotonic()
    codes = [c for c in codes if (day,c) not in _inflight]
    if codes and session(day,datetime.now(SH),calendar_state) in ('trading','auction'):
        await start_refresh(day,codes,started)
    return max(0,started+POLL-time.monotonic(),_backoff_until-time.monotonic())


async def run():
    # A session lock permits one collector even while service workers are replaced.
    while True:
        try:
            async with engine.connect() as leader:
                owns = (await leader.execute(text('SELECT pg_try_advisory_lock(889910009)'))).scalar()
                await leader.commit()
                if owns:
                    try:
                        while True:
                            await asyncio.sleep(await collect())
                    finally:
                        await leader.execute(text('SELECT pg_advisory_unlock(889910009)'))
                        await leader.commit()
        except Exception as exc:
            # During a service restart PostgreSQL can exit before the unlock. Preserve
            # the cancellation even when connection cleanup raises a database error.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from exc
            LOGGER.error('Quote collector unavailable (%s)',type(exc).__name__)
        await asyncio.sleep(POLL)


def start():
    global _loop
    if _loop is None or _loop.done():
        _loop = asyncio.create_task(run())


async def stop():
    if _loop:
        _loop.cancel()
        await asyncio.gather(_loop,return_exceptions=True)
    pending=set(_inflight.values())
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending,return_exceptions=True)
    _view_batches.clear()
    _inflight.clear()


def full_market_chart_quote(rows, received, code, previous, now):
    """A market snapshot's o/h/l describe the whole session; minute samples do not."""
    if not received or received > now:
        return None
    latest = None
    conflict = False
    for row in snapshot_records(rows):
        quote = normalized(row, now, code)
        if not quote or quote['open'] is None:
            continue
        stamp = quote_time(quote['quote_at'])
        clock = stamp.strftime('%H:%M:%S')
        if stamp > received or not ('09:30:00' <= clock <= '11:30:00' or '13:00:00' <= clock <= '15:00:00'):
            continue
        if latest and quote['quote_at'] < latest['quote_at']:
            continue
        if latest and quote['quote_at'] == latest['quote_at']:
            conflict |= any(latest[k] != quote[k] for k in ('open','high','low','price','prev_close'))
            continue
        # Receipt names survive local fallback; the original upstream alias may
        # not. Preserve that distinction rather than guessing from the row count.
        shares, amount = number(row.get('pv')), number(row.get('cje'))
        volume = None
        if shares and shares > 0 and amount and amount > 0:
            average = amount / shares
            if quote['low'] - .005 <= average <= quote['high'] + .005:
                volume = shares
        latest = {**quote, 'code':code, 'day':stamp.date().isoformat(), 'previous_session':previous,
                  'source':'local_market_snapshot', 'receipt_api':'market_snapshot_all', 'state':'archived',
                  'observed_at':received.astimezone(SH).isoformat(), 'volume_shares':volume,
                  'amount_yuan':amount if amount is not None and amount >= 0 else None}
        conflict = False
    return None if conflict else latest


async def market_snapshot_row(conn, code, now):
    full = code + ('.SH' if code.startswith('6') else '.BJ' if code.startswith(('4','8','92')) else '.SZ')
    # Filter inside PG. Shipping the full-market JSON per chart would turn a
    # change of stock into a multi-megabyte download.
    return (await conn.execute(text("""
        SELECT fetched_at,
          CASE WHEN jsonb_typeof(payload)='object' AND (payload ? :code OR payload ? :full)
            THEN jsonb_build_array(coalesce(payload->:code, payload->:full) ||
                                   jsonb_build_object('code',CAST(:code AS text)))
            ELSE jsonb_path_query_array(
              CASE WHEN jsonb_typeof(payload)='array' THEN payload
                   ELSE coalesce(payload->'list',payload->'items',payload->'todayList','[]'::jsonb) END,
              '$[*] ? (@.dm == $code || @.dm == $full || @.code == $code || @.code == $full || @.c == $code || @.c == $full)',
              jsonb_build_object('code',CAST(:code AS text),'full',CAST(:full AS text))) END AS rows
        FROM wb_evidence WHERE api='market_snapshot_all' AND trade_date=:day
        AND status IN ('ready','local') AND fetched_at<=:now
    """),dict(code=code,full=full,day=now.date().isoformat(),now=now))).mappings().first()


async def archived_snapshot(code, day, previous, now):
    """Last complete continuous-session observation, preserved at its true source time."""
    key = (code,day)
    mono = time.monotonic()
    cached = _chart_cache.get(key)
    if cached and mono < cached[0]:
        return cached[1]
    bounds = {name:now.replace(hour=hour,minute=minute,second=0,microsecond=0)
              for name,hour,minute in [('opening',9,30),('lunch',11,30),('restart',13,0),('closing',15,0)]}
    row = market = None
    try:
        async with engine.connect() as conn:
            row = (await conn.execute(text("""SELECT price,prev_close,pct,day_open AS open,
                    day_high AS high,day_low AS low,quote_at,observed_at,source
                FROM wb_quote_observations
                WHERE code=:code AND trade_date=:day AND source IN ('market_quote_multi','market_quote')
                  AND quote_at<=:now AND observed_at<=:now AND observed_at>=quote_at
                  AND observed_at<=quote_at+interval '20 seconds'
                  AND ((quote_at BETWEEN :opening AND :lunch) OR (quote_at BETWEEN :restart AND :closing))
                  AND day_open>0 AND day_low>0 AND prev_close>0
                  AND day_low<=least(price,day_open) AND greatest(price,day_open)<=day_high
                ORDER BY quote_at DESC LIMIT 1"""),
                dict(code=code,day=now.date(),now=now,**bounds))).mappings().first()
            market = await market_snapshot_row(conn,code,now)
    except (SQLAlchemyError,OSError) as exc:
        LOGGER.warning('Chart quote archive unavailable (%s)',type(exc).__name__)
    snapshot = None
    if row:
        values = {k:number(row[k]) for k in ('price','prev_close','pct','open','high','low')}
        if all(v is not None for v in values.values()):
            snapshot = dict(**values,code=code,day=day,previous_session=previous,state='archived',
                            quote_at=row['quote_at'].astimezone(SH).isoformat(),
                            observed_at=row['observed_at'].astimezone(SH).isoformat(),source=row['source'])
    market_quote = full_market_chart_quote(market['rows'], market['fetched_at'], code, previous, now) if market else None
    if market_quote and (not snapshot or market_quote['quote_at'] > snapshot['quote_at']):
        snapshot = market_quote
    _chart_cache[key] = (mono+POLL,snapshot)
    _chart_cache.move_to_end(key)
    while len(_chart_cache)>128:
        _chart_cache.popitem(last=False)
    return snapshot


async def daily_forming(history, code, anchor, view, now):
    """Overlay a real session print after the immutable, completed daily bars."""
    body = {**history, 'forming':None}
    day = now.date().isoformat()
    if view=='signal' or (view=='asof' and anchor!=day) or history.get('archive_selected'):
        return body
    if now.strftime('%H:%M')<'09:30' or now.weekday()>=5:
        return body
    completed = body.get('items') or []
    if completed and completed[-1]['t']>=day:
        return body
    try:
        state, previous = await trading_day(day)
    except (SQLAlchemyError,OSError):
        body['forming_unavailable']='当日交易日历暂不可用'
        return body
    if state!='open' or previous is None:
        return body
    quote = await archived_snapshot(code,day,previous,now)
    if not quote:
        body['forming_unavailable']='当日尚无已核验的开高低现价'
        return body
    # The newest session of a forward-adjusted series is on the raw scale.
    # Its previous close must corroborate the provider's ex-rights reference;
    # an older discontinuous or differently adjusted archive cannot do this.
    if completed and (completed[-1]['t']!=previous or abs(completed[-1]['c']-quote['prev_close'])>.005):
        body['forming_unavailable']='昨收与前复权历史尚未衔接'
        return body
    shares = quote.get('volume_shares')
    body['forming']=dict(t=day,o=quote['open'],h=quote['high'],l=quote['low'],c=quote['price'],
        pc=quote['prev_close'],v=shares/100 if shares is not None else None,a=quote.get('amount_yuan'),
        volume_unit='手' if shares is not None else None,source=quote['source'],
        asof=quote['quote_at'],observed_at=quote['observed_at'],complete=False,close_confirmed=False,
        provisional=True,session=session(day,now,state),
        adjustment='f' if completed else 'n',price_basis='matched_previous_close' if completed else 'standalone_quote')
    return body


async def with_chart_snapshot(result, now):
    phase = result['session']
    if (result['previous_session'] and result['day']==now.date().isoformat()
            and phase in ('trading','break','closed')
            and (result['state']!='fresh' or result['open'] is None)):
        result['chart_snapshot'] = await archived_snapshot(result['code'],result['day'],result['previous_session'],now)
    return result


async def get(code, day=None, *, wait_for_refresh=True):
    now = datetime.now(SH)
    today = now.date().isoformat()
    day = day or today
    calendar_state, previous = await trading_day(day) if today == day else (None,None)
    phase = session(day, now, calendar_state)
    active = phase in ('trading','auction')
    result = dict(code=code,day=day,previous_session=previous,session=phase,active=active,state='closed',price=None,pct=None,
                  prev_close=None,open=None,high=None,low=None,quote_at=None,checked_at=now.isoformat(),
                  source=None,chart_snapshot=None,poll_after_seconds=poll_delay(phase,now))
    if not active:
        return await with_chart_snapshot(result,now)
    key = (day,code)
    current = time.monotonic()
    item = _cache.get(key, {})
    task = _inflight.get(key)
    if not task and current >= max(item.get('next_at',0),_backoff_until):
        # Enrollment in a background pool does not itself imply a recent price.
        # The gateway, not the order in which stocks were clicked, meters sends.
        task = request_view(day,code)
    if task and wait_for_refresh:
        try:
            await asyncio.shield(task)
            item = _cache.get(key,{})
        except (TimeoutError,OSError):
            item = {**_cache.get(key,{}),'ok':False}
    end = datetime.now(SH)
    result.update(checked_at=end.isoformat(),session=session(day,end,calendar_state))
    result['active'] = result['session'] in ('trading','auction')
    if not result['active']:
        result['poll_after_seconds'] = poll_delay(result['session'],end)
        return await with_chart_snapshot(result,end)
    result['poll_after_seconds'] = max(POLL, math.ceil(max(item.get('next_at',0),_backoff_until)-time.monotonic()))
    quote = item.get('quote')
    if not quote:
        result['state']='warming' if task and not wait_for_refresh else 'unavailable'
        if result['state']=='warming':
            result['poll_after_seconds']=2
        return await with_chart_snapshot(result,end)
    result.update(quote,state='fresh' if item.get('ok') and timely_stamp(quote_time(quote['quote_at']),end) else 'delayed')
    return await with_chart_snapshot(result,end)


def _refresh_finished(task):
    if not task.cancelled() and (error := task.exception()) is not None:
        LOGGER.warning('报价后台采集未完成 %s', type(error).__name__)


async def local(code, day=None):
    """Return an existing local frame. A click only enrolls a batch subscriber."""
    result = await get(code,day,wait_for_refresh=False)
    snapshot=result.get('chart_snapshot') or {}
    stamp=result.get('quote_at') or snapshot.get('quote_at')
    source=result.get('source') or snapshot.get('source')
    return {**result, 'as_of':stamp, 'src_chain':[source] if source else [],
            'stale':result.get('state')!='fresh', 'fetched_live':False}


async def local_panel(code, day, *, api, cache, inflight, start, ttl, max_age, missing):
    """Lightweight drawer subscription. The request never waits for a wire slot.

    The collector's per-code task owns the actual fetch. Cold reads warm once,
    recent hits get a stale indicator and expiry never promotes a prior day.
    """
    clock=datetime.now(SH)
    today=clock.date().isoformat()
    day=day or today
    base=dict(as_of=None,src_chain=[],stale=True,fetched_live=False)
    if day!=today:
        return {**missing(code,day,'仅有当日瞬时快照'),**base}
    active=False
    if clock.weekday()<5 and session(day,clock,'open') in ('trading','auction'):
        try:
            state,_=await trading_day(day)
            active=state=='open'
        except (SQLAlchemyError,OSError,TimeoutError):
            pass  # An unknown exchange session must not issue an upstream request.
    now=time.monotonic()
    hit=cache.get(code)
    payload=hit[1] if hit and hit[1].get('date')==day else {}
    if payload:
        stamp=quote_time(payload.get('time'))
        fetched=quote_time(payload.get('fetched_at'))
        source_ok=stamp is not None and stamp.date()==clock.date() and stamp<=clock
        raw_age=(clock-stamp).total_seconds() if source_ok else None
        age=max(now-hit[0],raw_age or 0)
        base.update(as_of=stamp.isoformat() if source_ok else None,
                    fetched_at=fetched.isoformat() if fetched else None,src_chain=[api,'local_cache'])
    task=inflight.get(code)
    if task and task.done():
        task=None
    key=(api,day,code)
    if (active and not task and (not payload or now-hit[0]>=ttl)
            and now>=_panel_cooldown.get(key,0)
            and sum(not t.done() for t in inflight.values())<16):
        def completed(done):
            if done.cancelled():
                return
            _refresh_finished(done)
            if done.exception() is not None or done.result().get('status')!='ready':
                _panel_cooldown[key]=time.monotonic()+ttl
                _panel_cooldown.move_to_end(key)
                while len(_panel_cooldown)>128:
                    _panel_cooldown.popitem(last=False)
            else:
                _panel_cooldown.pop(key,None)
        task=start(code,day)
        task.add_done_callback(completed)
    if payload and (stamp is None or source_ok) and age<max_age:
        return {**payload,**base,'age_seconds':round(age,1),'refreshing':bool(task),
                'stale':not active or not source_ok or age>=ttl}
    reason='本地快照补齐中' if task else '尚无有效快照' if active else '休市或交易日历未确认'
    return {**missing(code,day,reason),**base,'status':'warming' if task else 'missing',
            'retry_after':2 if task else ttl}
