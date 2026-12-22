"""Local unadjusted minute panels. Only backfill_five may request market data."""
import asyncio
import csv
import os
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from bisect import bisect_right
from datetime import date, datetime, time, timedelta
from time import monotonic

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.market_hours import time_grid
from app.services import five_day_chart as minute, hour_chart as hour
from app.services.data_evidence import SH
from app.services.market_session import stored_calendar
from .liangmai_mapping import normalize_liangmai_session
from . import local_zip
from .market_minutes import read_market_minutes
from .period_sources import day_from_hours, local_bars
from .period_store import PeriodStore
from .store import ParquetStore
from .validation import eligible_times

_calendar = (0., ())
_FIVE_KEYS = ('chart_native_5:', 'minute_5:', 'intraday_5:', 'paper_morning_minute:',
              'paper_live_minute:', 'chart_intraday_5:')


@lru_cache(maxsize=2)
def _csv_sessions(path, revision):
    """Verify civil-day completeness before using a year to infer any market closure."""
    flags = defaultdict(dict)
    try:
        with path.open(encoding='utf-8-sig',newline='') as f:
            for row in csv.DictReader(f):
                if row['交易所'] != 'SSE':
                    continue
                day = date.fromisoformat(row['日期'])
                label = row['是否交易']
                if label not in ('交易','休市') or day in flags[day.year]:
                    return (), frozenset()
                flags[day.year][day] = label=='交易'
    except (OSError, ValueError, KeyError, UnicodeError, csv.Error):
        return (), frozenset()
    opened, verified = [], set()
    for year, entries in flags.items():
        first = max(date(year,1,1),date(1990,12,19))
        if len(entries)!=(date(year,12,31)-first).days+1 or min(entries)!=first or max(entries)!=date(year,12,31):
            continue
        opened.extend(d.isoformat() for d,v in entries.items() if v)
        verified.add(year)
    return tuple(opened),frozenset(verified)


def _archived_calendar():
    path = Path(os.environ.get('GUANMAI_TRADE_CALENDAR_CSV',
                               '/srv/guanmai/market/stock/A股数据_zip/交易日历.csv'))
    try:
        st = path.stat()
    except OSError:
        return (),frozenset()
    return _csv_sessions(path,(st.st_ino,st.st_mtime_ns,st.st_size))


_known_years = frozenset()


async def local_calendar():
    """Shared sorted, local-only calendar. Prefer a complete PG year over its older archive."""
    global _calendar, _known_years
    expiry, days = _calendar
    if expiry > monotonic():
        return days
    archive, pg = await asyncio.gather(asyncio.to_thread(_archived_calendar),
                                       asyncio.wait_for(stored_calendar(),timeout=.5),return_exceptions=True)
    if isinstance(archive,Exception):
        archive = (),frozenset()
    if isinstance(pg,(SQLAlchemyError,TimeoutError,OSError)):
        pg = ()
    elif isinstance(pg,BaseException):
        raise pg
    old, known = archive
    pg = {d for d in pg if date.fromisoformat(d).weekday()<5}
    months = defaultdict(set)
    for d in pg:
        months[int(d[:4])].add(d[5:7])
    full_pg = {y for y, m in months.items() if len(m)==12}
    days = tuple(sorted({d for d in old if int(d[:4]) not in full_pg} | pg))
    _known_years = known | full_pg
    _calendar = monotonic() + (30 if days else 1), days
    return days


async def window(day, size):
    days = await local_calendar()
    i = bisect_right(days, day)
    if not i:
        return 'unknown', [], None
    exact = days[i-1]==day
    if not exact and int(day[:4]) not in _known_years:
        return 'unknown', [], None
    selected = list(days[max(0,i-size):i])
    # Never bridge separated calendar vintages to invent a consecutive multi-day window.
    span = range(int(selected[0][:4]),int(day[:4])+1)
    if len(selected)>1 and any(year not in _known_years for year in span):
        return ('open',[day],None) if exact else ('unknown',[],None)
    return ('open' if exact else 'closed',selected,days[i-size-1] if i>size else None)


def _frequency(code):
    return (5, 'market_bj_kline') if hour.kline_market(code)[0] == 'market_bj_kline' else (1, 'kline_vip_history')


def _gaps(times):
    times = sorted(set(times))
    return dict(missing_times=times, missing_days=sorted({t[:10] for t in times}), count=len(times))


def _keys(code, interval):
    if interval == 1:
        prefixes = ['chart_intraday_1:']
    elif interval == 5 and not code.startswith('920'):
        prefixes = _FIVE_KEYS
    else:
        prefixes = [f'chart_native_{interval}:']
    return [p+code for p in prefixes]


async def _archive(code, days, interval):
    if not days:
        return []
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""SELECT payload FROM wb_evidence WHERE api=ANY(:keys)
            AND trade_date=ANY(:days) AND status IN ('ready','local') ORDER BY fetched_at"""),
            dict(days=days, keys=_keys(code, interval)))).scalars()
        return [r for payload in rows for r in minute.records(payload)
                if not code.startswith('920') or r.get('source_api') == 'market_bj_kline']


async def _nearest(code, before, intervals):
    store = ParquetStore()
    def partitions():
        suffixes = [f'{code}-{n}m.parquet' for n in intervals if n in (1, 5)]
        return max((p.name[5:] for p in store.root.glob('date=*') if p.name[5:] < before and
                    any((p / name).is_file() for name in suffixes)), default=None)
    async with engine.connect() as conn:
        db = (await conn.execute(text("""SELECT max(trade_date) FROM wb_evidence WHERE api=ANY(:keys)
              AND trade_date<:before AND status IN ('ready','local') AND row_count>0"""),
              dict(before=before, keys=[k for n in intervals for k in _keys(code,n)]))).scalar()
    primary = max(filter(None, [await asyncio.to_thread(partitions), db]), default=None)
    def previous_zip():
        end = (date.fromisoformat(before)-timedelta(days=1)).isoformat()
        for interval in intervals:
            candidate = local_zip.latest_day(code,end,interval)
            if candidate and (not primary or candidate>primary) and local_zip.read_bars(code,[candidate],interval):
                return candidate
        return None
    archived = await asyncio.to_thread(previous_zip)
    return max(filter(None,[primary,archived]), default=None)


async def _series(code, days, interval, now, *, on_partition=None):
    """Preserve warehouse values, complement missing slots from local PG evidence."""
    raw, bases = await asyncio.to_thread(local_bars, code, days, f'{interval}m')
    bars = minute.bars_by_day(raw, days, interval, now)
    missing = [d for d in days if any(t not in bars[d] for t in eligible_times(d,f'{interval}m',now))]
    if on_partition and any(bars.values()) and (missing or any(d not in bases for d in days if bars[d])):
        on_partition(bars,bases)
    if missing:
        archived = minute.bars_by_day(await _archive(code,missing,interval), missing, interval, now)
        for d, rows in archived.items():
            bars[d] = {**rows, **bars[d]}
    missing = [d for d in missing if any(t not in bars[d] for t in eligible_times(d,f'{interval}m',now))]
    if missing:
        packed = await asyncio.to_thread(local_zip.read_bars,code,missing,interval)
        for d, rows in minute.bars_by_day(packed,missing,interval,now).items():
            for hm, row in rows.items():
                if hm not in bars[d]:
                    bars[d][hm] = {**row, 'source':'local_unadjusted_zip'}
    if interval==1 and missing:
        # Native chart partitions/evidence always retain their OHLCV. Real tick
        # aggregates or observed quote points fill only absent labels in a five-day curve.
        missing = [d for d in missing if any(hm not in bars[d] for hm in eligible_times(d,'1m',now))]
        for d, samples in (await read_market_minutes(code,missing,now)).items():
            for hm, sample in samples.items():
                if sample.get('previous_close'):
                    bases.setdefault(d,sample['previous_close'])
                bars[d].setdefault(hm,dict(
                    t=sample['time'],time=hm,o=sample['open'],h=sample['high'],l=sample['low'],c=sample['close'],
                    v=sample['volume_lots'],a=sample['amount_yuan'],source=sample['source'],
                    **{k:sample[k] for k in ('price_kind','source_at','observed_at','quality','bucket_start','volume_basis') if k in sample}))
    return bars, bases


async def _quote_bases(code, days):
    """Read independently recorded same-session previous closes by indexed day/code."""
    if not days:
        return {}
    async with engine.connect() as conn:
        records = await conn.execute(text("""SELECT DISTINCT ON(trade_date) trade_date,prev_close
              FROM wb_quote_observations WHERE code=:code AND trade_date=ANY(:days) AND prev_close>0
              ORDER BY trade_date,quote_at"""), dict(code=code,days=[date.fromisoformat(d) for d in days]))
        return {d.isoformat():float(pc) for d,pc in records}


def _five_body(code, day, state, days, previous, bars, bases, now, resolutions=None):
    closes = {d:{'c':rs['15:00']['c']} for d,rs in bars.items() if '15:00' in rs}
    sessions = []
    for prev, d in zip([previous, *days[:-1]], days):
        interval, api = resolutions[d] if resolutions else _frequency(code)
        prior, label = minute.baseline(d, prev, bases.get(d), closes, bars[d])
        session = minute.session_rows(d, bars[d], interval, now, prior, label)
        sources = set()
        for item in session['items']:
            bar = bars[d][item['time']]
            item.update({k:bar[k] for k in ('price_kind','source_at','observed_at','quality','bucket_start') if k in bar})
            source = bar.get('source',api)
            sources.add(source)
            if source != api:
                item['source'] = source
        session['source'] = '+'.join(sorted(sources)) if sources else api
        sessions.append(session)
    observed = [s['day'] for s in sessions if s['items']]
    gaps = _gaps(s['day']+' '+hm+':00' for s in sessions for hm in s['missing_times'])
    status = ('calendar_unknown' if state=='unknown' else 'partial' if gaps['count'] and observed
              else 'missing' if gaps['count'] else 'ready' if observed else 'pending')
    return dict(code=code, day=day, days=sessions, anchor_close=sessions[0]['previous_close'] if sessions else None,
                requested_session=state, requested_days=days, status=status, available_from=observed[0] if observed else None,
                through_day=observed[-1] if observed else None,
                adjustment='n', gaps=gaps)


async def local_five(code, day, now, *, fallback=True, on_partition=None):
    state, days, previous = await window(day,5)
    interval, _ = _frequency(code)
    # Start with true local 1m data even for Beijing symbols. The BJ native
    # historical adapter only offers five-minute bars; keep that resolution explicit.
    resolutions = {d:(1,'kline_vip_history') for d in days}
    def first_frame(bars,bases):
        on_partition(_five_body(code,day,state,days,previous,bars,bases,now,resolutions))
    bars, bases = await _series(code,days,1,now,on_partition=first_frame if on_partition else None)
    if interval==5:
        incomplete = [d for d in days if any(hm not in bars[d] for hm in eligible_times(d,'1m',now))]
        if incomplete:
            coarse, coarse_bases = await _series(code,incomplete,5,now)
            for d in incomplete:
                if coarse[d] and len(coarse[d])*5>len(bars[d]) and max(coarse[d])>=max(bars[d],default=''):
                    bars[d],resolutions[d] = coarse[d],_frequency(code)
                    if d in coarse_bases:
                        bases[d] = coarse_bases[d]
    bases.update(await _quote_bases(code,[d for d in days if d not in bases and bars[d]]))
    body = _five_body(code,day,state,days,previous,bars,bases,now,resolutions)
    if fallback and days and body['status']=='missing':
        # If the minute source is absent for the entire window, a local 5m
        # reference can still show the price curve. Keep every original 1m gap.
        if interval==1:
            coarse, coarse_bases = await _series(code,days,5,now)
            if any(coarse.values()):
                coarse_bases.update(await _quote_bases(code,[d for d in days if coarse[d] and d not in coarse_bases]))
                reference = _five_body(code,day,state,days,previous,coarse,coarse_bases,now,
                                       {d:(5,'kline_history') for d in days})
                return _five_reference(body, reference)
        old = await _nearest(code, days[0], [1,5])
        if old:
            prior = await local_five(code,old,now,fallback=False)
            if not prior['through_day'] and interval==1:
                state, earlier, previous = await window(old,5)
                coarse, coarse_bases = await _series(code,earlier,5,now)
                prior = _five_body(code,old,state,earlier,previous,coarse,coarse_bases,now,
                                   {d:(5,'kline_history') for d in earlier})
            if prior['through_day']:
                return _five_reference(body,prior)
    return body


def _five_reference(body,reference):
    # Preserve the dated sessions used by existing clients. These points may
    # come from an earlier date or a coarser interval, never a synthetic minute.
    return {**body, 'days':reference['days'], 'status':'partial',
            'anchor_close':reference['anchor_close'], 'through_day':reference['through_day'],
            'available_from':reference['available_from'],
            'display_history':dict(day=reference['through_day'], display_only=True, source='local',
                reason='所选区间缺少分钟数据，显示本地已记录行情')}



def _cached_native(code, days, interval, end):
    """Use only explicitly native completed candles in compatible unadjusted render snapshots."""
    if not days:
        return {}
    store = PeriodStore()
    kind = '5m' if interval==5 else '1h'
    bars = {}
    directory = store.root / code / kind
    for f in sorted(directory.glob('anchor=*.parquet'), reverse=True):
        anchor = f.stem.removeprefix('anchor=')
        if anchor < days[0] or (date.fromisoformat(anchor)-date.fromisoformat(days[-1])).days > 40:
            continue
        saved = store.read(code,kind,anchor)
        if not saved:
            continue
        body, _ = saved
        if body.get('code')!=code or body.get('interval')!=interval or body.get('adjustment')!='n':
            continue
        rows = [r for r in body.get('items',()) if r.get('source')==f'量脉原生{interval}分钟'
                and r.get('complete') is True and (not code.startswith('920') or
                                                   r.get('source_api')=='market_bj_kline')]
        for t,bar in hour.read_bars(rows,days,interval,end).items():
            bars.setdefault(t,bar)
    return bars


async def _zip_bars(code, days, interval, end):
    if not days:
        return {}
    raw = await asyncio.to_thread(local_zip.read_bars,code,days,interval)
    bars = hour.read_bars(raw,days,interval,end)
    for row in bars.values():
        row.update(source=f'本地归档原生{interval}分钟',source_api='local_unadjusted_zip')
    return bars


def _four_hours(body):
    result = day_from_hours(body)
    hourly = {r['t']:r for r in body['items']}
    for row in result['items']:
        parts = [hourly[row['t'][:10]+' '+hm+':00']['source'] for hm in hour.SIXTY]
        if '本地归档原生60分钟' in parts:
            labels = dict.fromkeys(parts)
            row['source'] = '＋'.join(f'{parts.count(label)}根{label}' for label in labels)+'合成'
    return result


async def _bars_body(code, days, interval, end, *, local_five=None):
    cutoff = end.strftime('%Y-%m-%d %H:%M:%S')
    hourly = {}
    need = days
    if interval != 5:
        hourly = hour.read_bars(await _archive(code, days, 60), days, 60, end)
        warehouse, _ = await asyncio.to_thread(local_bars, code, days, '60m')
        hourly = {**hour.read_bars(warehouse, days, 60, end), **hourly}
        missing_native = [d for d in days if any((key:=d+' '+hm+':00')<=cutoff and key not in hourly
                                                 for hm in hour.SIXTY)]
        hourly = {**await _zip_bars(code,missing_native,60,end), **hourly}
        if local_five is not None and missing_native:
            hourly = {**await asyncio.to_thread(_cached_native,code,missing_native,60,end), **hourly}
        need = [d for d in days if any(d+' '+g[0]+':00' <= cutoff and d+' '+g[-1]+':00' not in hourly
                                       for g in hour.HOURS)]
    raw, _ = await asyncio.to_thread(local_bars, code, need, '5m')
    bars = hour.read_bars(raw, need, 5, end)
    missing = [d for d in need if any((t:=d+' '+hm+':00')<=cutoff and t not in bars for hm in hour.FIVE)]
    archive = hour.read_bars(await _archive(code, missing, 5), missing, 5, end)
    supplementary=local_five or {}
    # A sampled or minute-derived candle may only fill a hole in an original five-minute candle.
    # A verified native archive can also supersede a stored tick-derived bar of the same timestamp.
    primary={**archive,**bars}
    for t,r in archive.items():
        if primary[t]['source'] not in ('量脉原生5分钟','本地归档原生5分钟') and r['source']=='量脉原生5分钟':
            primary[t]=r
    bars={**supplementary,**primary}
    # Complete native minutes own the price path. Keep the independently reported
    # native five-minute OHLC beside it when the two conventions disagree at open.
    for stamp,row in supplementary.items():
        if row.get('source')!='本地原生1分钟合成' or stamp not in primary:
            continue
        reported=primary[stamp]
        same=all(abs(row[k]-reported[k])<0.00001 for k in ('o','h','l','c'))
        merged=dict(row,five_minute_check='verified' if same else 'ohlc_mismatch')
        if not same:
            merged['reported_5m']={k:reported.get(k) for k in ('o','h','l','c','source','source_api')}
        if row.get('v') is None and reported.get('v') is not None:
            merged.update(v=reported['v'],a=reported.get('a'),volume_basis=reported.get('volume_basis'),
                          volume_source=reported.get('source_api') or reported.get('source'))
        bars[stamp]=merged
    def missing_inputs():
        return [t for d in need for block in hour.HOURS if interval==5 or d+' '+block[-1]+':00' not in hourly
                for hm in block if (t:=d+' '+hm+':00')<=cutoff and t not in bars]
    times = missing_inputs()
    if times:
        packed = await _zip_bars(code,sorted({t[:10] for t in times}),5,end)
        bars = {**packed, **bars}
        times = missing_inputs()
    if times:
        if interval!=5:
            cached = await asyncio.to_thread(_cached_native,code,need,60,end)
            hourly = {**cached, **hourly}
            times = missing_inputs()
        if times:
            cached = await asyncio.to_thread(_cached_native,code,sorted({t[:10] for t in times}),5,end)
            bars = {**cached, **bars}
            times = missing_inputs()
    body = dict(code=code, interval=5 if interval==5 else 60, trade_days=days, cutoff=end.isoformat(),
                adjustment='n', note='按交易时段收盘。形成中的K线单列，成交量和成交额沿用源单位。',
                **hour.build(days, 5 if interval==5 else 60, end, bars, hourly))
    body['gaps'] = _gaps(times)
    if interval == 240:
        body = _four_hours(body)
    return body


async def local_bars_panel(code, day, period, now):
    interval = {'5m':5, '1h':60, '4h':240}[period]
    from app.services.period_sources import HOUR_SESSIONS
    state, days, _ = await window(day, 5 if interval==5 else HOUR_SESSIONS)
    end = min(now,datetime.combine(date.fromisoformat(day),time(15),SH))
    body = await _bars_body(code,days,interval,end)
    if state=='unknown':
        body['status']='calendar_unknown'
    elif days and body['status']=='missing':
        old = await _nearest(code,days[0],[5] if interval==5 else [5,60])
        if old:
            prior = await _bars_body(code,[old],interval,datetime.combine(date.fromisoformat(old),time(15),SH))
            if prior['items']:
                body.update(items=prior['items'],status='partial',through_day=old)
    return body


def _persist(code, sessions, days, now):
    """Insert only absent source timestamps, retaining collector corrections and units."""
    interval, api = _frequency(code)
    store = ParquetStore()
    for s in sessions:
        d = s.get('day')
        if d not in days or s.get('interval')!=interval or s.get('source')!=api:
            continue
        batch = normalize_liangmai_session(code,d,{'days':[s]},now=now)
        if batch.rows:
            store.upsert(batch, missing_only=True)


async def backfill_five(code, day, now, upstream, *, cached_body=None):
    state, days, previous = await window(day,5)
    if not days:
        return await local_five(code,day,now)
    if cached_body and cached_body.get('code')==code and cached_body.get('adjustment','n')=='n':
        await asyncio.to_thread(_persist,code,cached_body.get('days',[]),days,now)
    local = await local_five(code,day,now,fallback=False)
    if not local['gaps']['count']:
        return local
    interval, api = _frequency(code)
    # One logical request per five-session window, including the live day.
    # The ET bound is the exchange close; never render or persist future bars.
    # New live points come from local samples and the explicit watch collector.
    session_end = datetime.combine(date.fromisoformat(days[-1]),time(15),SH)
    end = min(now,session_end)
    _, full = hour.kline_market(code)
    params = dict(full_code=full,interval=str(interval),cq='n',st=days[0].replace('-','')+'093000',
                  et=session_end.strftime('%Y%m%d%H%M%S'),lt=len(days)*len(time_grid(interval)))
    if interval==1:
        # This is a local history-job descriptor; the worker requests each 60-bar segment separately.
        params.pop('lt')
    result = await upstream(api,params,ttl=15 if day==now.date().isoformat() else 3600)
    if not result.get('ok'):
        raise RuntimeError('量脉五日行情请求失败')
    data = minute.bars_by_day(result.get('data'),days,interval,end)
    need = set(local['gaps']['missing_days'])
    if not any(data[d] for d in need):
        raise RuntimeError('量脉未返回缺口交易日的有效行情')
    prior = {s['day']:s['previous_close'] for s in local['days'] if s.get('previous_close')}
    fresh = _five_body(code,day,state,days,previous,data,prior,now)
    await asyncio.to_thread(_persist,code,fresh['days'],need,now)
    return await local_five(code,day,now)


async def publish_history(dataset, day, params, payload):
    """Worker-side only. Promote an exact unadjusted minute response to chart_bars."""
    from app.datahub.service import IncompleteHistory
    from app.liangmai.parsing import records
    from app.services.data_evidence import quote_time
    from .models import check_code, check_day

    if dataset!='kline_vip_history' or str(params.get('interval'))!='1' or params.get('cq')!='n':
        return
    code = check_code(params['full_code'].split('.')[0])
    day = check_day(day)
    start,end = quote_time(params.get('st')),quote_time(params.get('et'))
    if not start or not end or end.date().isoformat()!=day or end<start:
        raise ValueError('分钟回执缺少可核验的起止时间')
    now = datetime.now(SH)
    cutoff = min(now,end)
    state, window_days, previous = await window(day,5)
    days = [d for d in window_days if d>=start.date().isoformat()]
    if not days or days[0]!=start.date().isoformat() or days[-1]!=day:
        raise IncompleteHistory('请求区间交易日历未核齐')
    # Accept rows explicitly belonging to this symbol or the symbol-bound provider
    # response without a redundant symbol column. Reject conflicting per-row identity.
    selected = []
    for r in records(payload):
        if any(str(r[k]).split('.')[0]!=code for k in ('code','full_code','ts_code','dm') if r.get(k)):
            continue
        if r.get('cq','n')!='n' or str(r.get('interval','1'))!='1':
            continue
        stamp = quote_time(r.get('t'))
        if stamp and start<=stamp<=cutoff:
            selected.append(r)
    native = minute.bars_by_day(selected,days,1,cutoff)
    packet = _five_body(code,day,state,days,previous,native,{},cutoff)
    await asyncio.to_thread(_persist,code,packet['days'],set(days),now)
    # Verify actual persisted native minutes, even when the upstream returned a
    # partial listing. Counter-only quotes never satisfy this storage check.
    stored,_ = await asyncio.to_thread(local_bars,code,days,'1m')
    seen = {(r['t'][:10],r['t'][11:16]) for r in stored}
    missing = sum((d,hm) not in seen for d in days for hm in time_grid(1)
                  if start.strftime('%Y-%m-%d %H:%M')<=d+' '+hm<=cutoff.strftime('%Y-%m-%d %H:%M'))
    if missing:
        raise IncompleteHistory(f'请求区间仍缺 {missing} 个原生分钟时点')
