"""Render the same validated Parquet minute snapshot as /intraday."""
import asyncio
from bisect import bisect_left
from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.market_hours import time_grid
from app.services import five_day_chart as minute
from app.services.data_evidence import SH
from .local_minutes import _keys, local_calendar
from . import local_zip
from .market_minutes import chart_sources, merge_batch, read_market_minutes
from .models import check_code, check_day
from .store import ParquetStore
from .validation import SESSION_INTRADAY


def _previous(store, code, day):
    # Look only backwards. A later session is not evidence about the requested day.
    for partition in sorted(store.root.glob('date=*'), reverse=True):
        candidate = partition.name[5:]
        if candidate < day and any((partition / f'{code}-{freq}.parquet').is_file() for freq in SESSION_INTRADAY):
            batch = store.read_intraday(code, candidate)
            if batch:
                return candidate, batch
    return None, None


def _session(day, batch):
    interval = SESSION_INTRADAY[batch.frequency]
    baseline = next((r['previous_close'] for r in batch.rows if r.get('previous_close')), None)
    grid = time_grid(interval)
    items = []
    for row in batch.rows:
        items.append(dict(t=row['time'], time=row['time'][11:16], o=row['open'], h=row['high'],
                          l=row['low'], c=row['close'], a=row['amount_yuan'], v=row['volume_lots'],
                          avg_price=row['avg_price'], pct=round((row['close']/baseline-1)*100, 4) if baseline else None,
                          **{key:row[key] for key in ('src','source','source_at','fetched_at','observed_at','price_kind','quality','bucket_start','input_frequency','volume_basis',
                                'turnover_evidence','turnover_received_at','reported_lots','candidate_shares')
                             if key in row}))
    # 09:30 是集合竞价分钟（连续竞价 09:31 起），只缺它不算缺口，status 也跟着走。
    missing = [t for t in batch.quality['missing_times'] if not (interval == 1 and t == '09:30')]
    return dict(day=day, interval=interval, items=items, expected_times=grid,
                available_through=grid[batch.quality['expected']-1], missing_times=missing,
                previous_close=baseline, previous_close_source='本地分钟仓昨收' if baseline else None,
                source='+'.join(sorted({r['source'] for r in batch.rows})),
                amount_unit='元' if any(r['amount_yuan'] is not None for r in batch.rows) else None,
                volume_unit='手' if any(r['volume_lots'] is not None for r in batch.rows) else None,
                status='partial' if missing else 'ready')


async def _archived(code, day, now):
    """Seek the last usable evidence date per native resolution on (api,trade_date)."""
    keys = {api:interval for interval in (1,5) for api in _keys(code, interval)}
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""
            WITH latest AS (
              SELECT k.api,v.trade_date,v.payload,v.fetched_at
              FROM unnest(CAST(:keys AS text[])) AS k(api)
              CROSS JOIN LATERAL (
                SELECT trade_date,payload,fetched_at FROM wb_evidence
                WHERE api=k.api AND trade_date<=:day AND status IN ('ready','local') AND row_count>0
                ORDER BY trade_date DESC LIMIT 1
              ) AS v
            )
            SELECT api,trade_date,payload,fetched_at FROM latest
            WHERE trade_date=(SELECT max(trade_date) FROM latest) ORDER BY fetched_at
        """), dict(keys=list(keys), day=day))).all()
    if not rows:
        return None, None, None
    actual = rows[0].trade_date
    by_step = {}
    for api, _, payload, _ in rows:
        interval = keys[api]
        by_step.setdefault(interval, {}).update(minute.bars_by_day(payload, [actual], interval, now)[actual])
    valid = [(len(bars)*step-int('09:30' in bars), -step, bars) for step,bars in by_step.items() if bars]
    if not valid:
        return None, None, None
    _, step, bars = max(valid, key=lambda choice: choice[:2])
    step = -step
    # A minute's pc often means the preceding minute. Keep percentage unavailable
    # unless the independently observed daily previous close exists.
    async with engine.connect() as conn:
        baseline = (await conn.execute(text("""
            SELECT prev_close FROM wb_quote_observations WHERE code=:code AND trade_date=:day
            AND prev_close>0 ORDER BY quote_at LIMIT 1
        """), dict(code=code, day=date.fromisoformat(actual)))).scalar()
    session = minute.session_rows(actual, bars, step, now, float(baseline) if baseline else None,
                                  '同日个股报价' if baseline else None)
    session['source'] = '本地行情证据 · ' + ' / '.join(sorted({api for api,_,_,_ in rows if keys[api]==step}))
    latest = max(stamp for api,_,_,stamp in rows if keys[api]==step)
    return actual, session, latest.isoformat()


def _zip_session(code, day, now):
    for interval in (1,5):
        raw = local_zip.read_bars(code, [day], interval)
        if not raw:
            continue
        bars = {r['t'][11:16]:dict(r, time=r['t'][11:16]) for r in raw}
        session = minute.session_rows(day, bars, interval, now, None, None)
        session['source'] = raw[-1]['source']
        return session, raw[-1]['source_fetched_at']
    return None, None


async def _calendar_state(day):
    try:
        dates = await asyncio.wait_for(local_calendar(), timeout=.035)
    except (TimeoutError, OSError, SQLAlchemyError):
        dates = ()
    if not dates or day < dates[0] or day > dates[-1]:
        return 'unknown'
    return 'open' if dates[bisect_left(dates, day)] == day else 'closed'


async def local_trend(code, day):
    check_code(code)
    check_day(day)
    store = ParquetStore()
    now = datetime.now(SH)
    # Read the local market-minute SQL/archive and existing native partitions.
    # The trend route, including a miss, never calls the vendor.
    samples, (native, coarse) = await asyncio.gather(read_market_minutes(code,[day],now),
                                                     asyncio.to_thread(chart_sources,store,code,day,now))
    batch = merge_batch(code,day,native,samples.get(day),now,coarse=coarse)
    through = day if batch else None
    state = 'open'
    before_open = day == now.date().isoformat() and now.strftime('%H:%M') < '09:30'
    observed = batch.quality['observed_at'] if batch else None
    session = _session(day, batch) if batch else None
    if not session and not before_open and date.fromisoformat(day).weekday()<5:
        # An exact validated archive is independent of calendar DB availability and
        # avoids two further lookups on a rotational drive.
        session, observed = await asyncio.to_thread(_zip_session, code, day, now)
        if session:
            through = day
    if not session:
        if date.fromisoformat(day).weekday() >= 5:
            state = 'closed'
        elif before_open:
            state = await _calendar_state(day)
        else:
            async def archive():
                try:
                    return await asyncio.wait_for(_archived(code, day, now), timeout=.035)
                except (TimeoutError, OSError, SQLAlchemyError):
                    return None, None, None
            state, (through, session, observed), (prior, prior_batch), zip_day = await asyncio.gather(
                _calendar_state(day), archive(), asyncio.to_thread(_previous, store, code, day),
                asyncio.to_thread(local_zip.latest_day, code, day))
            # Check the latest actual day first; the archive calendar also covers years
            # before the PostgreSQL exchange calendar starts. Never use a later price.
            newest = max(filter(None, (through, prior)), default='')
            if zip_day and zip_day < day and zip_day >= newest and state == 'open':
                if zip_day > newest or not session or session['interval']>1 or session['missing_times']:
                    archived_session, archive_stamp = await asyncio.to_thread(_zip_session, code, zip_day, now)
                    if archived_session:
                        through, session, observed = zip_day, archived_session, archive_stamp
            if through == day:
                state = 'open'
            elif state == 'open' and prior and (not through or prior >= through):
                through, batch = prior, prior_batch
                session, observed = _session(prior, batch), batch.quality['observed_at']
            elif state != 'open':
                through, session, observed = None, None, None

    missing_days = [day] if state == 'open' and not before_open and through != day else []
    missing_times = [f'{through} {hm}:00' for hm in session['missing_times']] if session else []
    if missing_times and through not in missing_days:
        missing_days.append(through)
    gaps = dict(missing_days=sorted(missing_days), missing_times=missing_times,
                count=len(missing_times) + int(day in missing_days and through != day))
    stale = bool(session and (through != day or (batch and batch.quality['stale']) or
                 (not batch and day==now.date().isoformat() and session['missing_times'] and
                  session['missing_times'][-1] == session['available_through'])))
    status = ('partial' if gaps['count'] else 'ready') if session else {
        'closed':'closed', 'unknown':'calendar_unknown', 'open':'pending' if before_open else 'missing'}[state]
    age = max(0, int((now - datetime.fromisoformat(observed)).total_seconds())) if observed else 0
    return dict(code=code, day=day, requested_session=state, through_day=through, status=status,
                days=[session] if session else [], anchor_close=session['previous_close'] if session else None,
                adjustment='n', stale=stale, gaps=gaps,
                cache=dict(hit=bool(session and through==day), source='local', stale=stale,
                           age_seconds=age, refreshed_at=observed, bars=len(session['items']) if session else 0,
                           missing_days=gaps['missing_days']))
