"""Local period charts and bounded, exact-gap delivery to the existing history lane."""
import asyncio
from collections import OrderedDict
from datetime import date, datetime, time, timedelta
from contextlib import closing
from functools import lru_cache
import hashlib
import sqlite3
import json
import os
from pathlib import Path
from time import monotonic

from pydantic_core import from_json, to_json
from sqlalchemy import text
from app.chart_feed import local_minutes
from app.chart_feed.minute_pack import pack_path
from app.chart_feed.models import BarBatch, check_code, check_day
from app.chart_feed.period_store import PeriodStore, _replacement
from app.chart_feed.store import ParquetStore, _write_lock
from app.datahub.parquet_query import minute_range
from app.database import engine
from app.liangmai.bar_units import verified_lots
from app.services import daily_warehouse, hour_chart, minute_bars
from app.chart_feed import published_candles, snapshot_curve
from app.services.data_evidence import SH, quote_time
from app.services.market_minute_archive import archive_path

CALENDAR={'day','week','month','year'}
VERSION=14
# Cost-effective multi-day windows (2026-12-12, 同花顺-style): 1h/4h render 110
# trading sessions (~5 months, 440 hourly / 110 four-hour candles); the 5m chart
# renders 5 trading sessions (240 candles). Both are served from the local
# warehouse; the read path never pulls.
HOUR_SESSIONS=110
FIVE_SESSIONS=5
NATIVE_MINUTES={'kline_vip_history','kline_history','market_bj_kline','local_unadjusted_zip'}
HOUR_GRID=[dict(start=a,end=b) for a,b in [('09:30','10:30'),('10:30','11:30'),('13:00','14:00'),('14:00','15:00')]]


def _versions(paths):
    out=[]
    for p in paths:
        try:
            st=p.stat()
            out.append([str(p),st.st_ino,st.st_size,st.st_mtime_ns])
        except FileNotFoundError:
            continue
    return out


def _stock_digest(path,code):
    """Fingerprint exactly the rows the local daily reader consumes, including in-place corrections."""
    if not path.is_file():
        return None
    digest=hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2)) as conn:
        conn.execute('BEGIN')
        tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        selects={
            'series':("adjustment,fetched_at,endpoint,CAST(payload AS BLOB)","code=? AND adjustment='f' ORDER BY code"),
            'series_windows':('id,fetched_at,endpoint,CAST(payload AS BLOB)','code=? ORDER BY id'),
            'checks':('start,end,status,checked_at,CAST(detail AS BLOB)','code=? ORDER BY start,end'),
        }
        for table,(fields,where) in selects.items():
            if table not in tables:
                continue
            for row in conn.execute(f'SELECT {fields} FROM {table} WHERE {where}',(code,)):
                digest.update(table.encode())
                for value in row:
                    if value is None:
                        digest.update(b'N')
                    else:
                        data=value if isinstance(value,bytes) else str(value).encode()
                        digest.update(b'D'+len(data).to_bytes(8,'big'))
                        digest.update(data)
    return digest.hexdigest()


async def revision(code,day,period,view,now):
    d=date.fromisoformat(day)
    if period in CALENDAR:
        from app.services.history_catalog import chart_cutoff
        from app.services import fuyao_daily
        root=daily_warehouse.ROOT
        db=root/'daily_unified.sqlite3'
        csv=Path(os.getenv('GUANMAI_DAILY_CSV_ROOT','/srv/guanmai/market/stock/A股数据'))/code/(code+'_daily_qfq.csv')
        from app.chart_feed.listing_dates import listing_file, ipo_file
        paths=[root/'history_index.sqlite3',csv,root/'chart_daily_revisions'/f'{code}.parquet',listing_file(),ipo_file(),PeriodStore().path(code,period,day)]
        paths.append(fuyao_daily._root()/'manifest.json')
        key=chart_cutoff(day,view,today=now)
        apis=['daily:'+code,'market_quote:'+code,'basic_trade_calendar','sector_of_stock:'+code,
              'limit_prices:'+code,'paper_live_limits:'+code,'basic_stock_list','market_snapshot_all',
              'stockpool_strong','stockpool_broken_board','stockpool_subnew']
    else:
        _,sessions,_=await local_minutes.window(day,FIVE_SESSIONS if period=='5m' else HOUR_SESSIONS)
        if sessions:
            day=sessions[-1]
            d=date.fromisoformat(day)
        bars=ParquetStore()
        window_days=sessions or [day]
        paths=[]
        if d == now.date():
            # An independent counter can become available after the price
            # projection. Invalidate cached aggregates on either SQLite write.
            dots=snapshot_curve.path_for(day)
            paths.extend((dots,Path(str(dots)+'-wal')))
        for wd in window_days:
            paths.append(published_candles.tail_path(wd))
            market=archive_path(date.fromisoformat(wd))
            paths.extend([bars._path(code,wd,f) for f in ('1m','5m','60m')]
                         +[pack_path(bars.root,wd),pack_path(bars.root,wd).with_name('turnover.parquet'),
                           pack_path(bars.root,wd).with_name('rechecked.parquet'),market,market.parents[1]/'calibrated'/wd/'minute.parquet',
                           market.parent.parent/'ticks'/wd/'minute.parquet'])
            for interval in (5,60):
                _,folders=local_minutes.local_zip._folders(code,interval)
                name=wd.replace('-','')+f'_{interval}min.zip'
                paths.extend(folder/wd[:7]/name for folder in folders)
                _,year_folder=local_minutes.local_zip._year_folder(code,interval)
                paths.append(year_folder/f'{wd[:4]}_{interval}min.zip')
        for kind in ('1h','5m'):
            paths.extend((PeriodStore().root/code/kind).glob('anchor=*.parquet'))
        # The scheduled end can advance without a market write (e.g. a missing last bucket).
        key=[now.strftime('%Y-%m-%d %H:%M') if d==now.date() and now.time()<time(15,1) else 'close']
        apis=local_minutes._keys(code,5)+local_minutes._keys(code,60)
    if period in CALENDAR:
        disk,stock=await asyncio.gather(asyncio.to_thread(_versions,paths),asyncio.to_thread(_stock_digest,db,code))
        disk.append([str(db),code,stock])
        if view == 'latest' and code.startswith('92'):
            # Rebuild only BJ display caches that may contain pre-IPO flat bars.
            disk.append(['bj-listing', 1])
    else:
        disk,published=await asyncio.gather(asyncio.to_thread(_versions,paths),
            asyncio.to_thread(published_candles.revision,code,window_days,now))
        disk.append(published)
    async with engine.connect() as conn:
        sql_days=[day] if period in CALENDAR else window_days
        # wb_market_minute(_calibration).trade_date is a DATE column; asyncpg
        # needs date objects, while wb_evidence.trade_date is TEXT.
        sql_dates=[date.fromisoformat(d) for d in sql_days]
        stamp=await conn.scalar(text('SELECT max(fetched_at) FROM wb_evidence WHERE api=ANY(:apis) AND trade_date=ANY(:days)'),
                                dict(apis=apis,days=sql_days))
        local=calibrated=None
        if period not in CALENDAR:
            local=await conn.scalar(text("""SELECT max(observed_at) FROM wb_market_minute
                     WHERE trade_date=ANY(:ds) AND code=:code AND observed_at<=:now"""),dict(ds=sql_dates,code=code,now=now))
            if await conn.scalar(text("SELECT to_regclass('wb_market_minute_calibration') IS NOT NULL")):
                calibrated=await conn.scalar(text("""SELECT max(observed_at) FROM wb_market_minute_calibration
                       WHERE trade_date=ANY(:ds) AND code=:code AND observed_at<=:now"""),dict(ds=sql_dates,code=code,now=now))
    return [VERSION,key,disk,str(stamp),str(local),str(calibrated)]


def _location(code,day,period):
    return Path(os.environ.get('GUANMAI_PERIOD_JSON_ROOT',PeriodStore().root))/check_code(code)/period/(check_day(day)+'.json')


@lru_cache(maxsize=12)
def _calendar_file(path,identity):
    # The writer uses atomic replacement. Reusing a decoded file never bypasses the
    # current source fingerprint comparison below, including after another process writes.
    return from_json(path.read_bytes())


def _read(path,variant,generation):
    try:
        stat=path.stat()
        if path.parent.name in CALENDAR and stat.st_size<=4*1024*1024:
            cached=_calendar_file(path,(stat.st_dev,stat.st_ino,stat.st_ctime_ns,stat.st_mtime_ns,stat.st_size))
        else:
            cached=from_json(path.read_bytes())
        row=cached['variants'][variant]
        # A reader-version bump invalidates every cached variant, including ones
        # whose source fingerprint did not move (e.g. join logic changed).
        if cached.get('version')==VERSION and row['revision']==generation and cached['code']==path.parent.parent.name and cached['day']==path.stem:
            return row['body']
    except (FileNotFoundError,ValueError,KeyError,TypeError):
        pass


def _save(path,variant,generation,body,stamp):
    path.parent.mkdir(parents=True,exist_ok=True)
    with _write_lock(path.with_suffix('.json.lock')):
        try:
            saved=from_json(path.read_bytes())
            variants=saved['variants'] if saved['code']==path.parent.parent.name and saved['day']==path.stem else {}
        except (FileNotFoundError,ValueError,KeyError,TypeError):
            variants={}
        variants[variant]=dict(revision=generation,body=body,built_at=stamp)
        with _replacement(path) as stream:
            stream.write(to_json(dict(version=VERSION,code=path.parent.parent.name,period=path.parent.name,
                day=path.stem,built_at=stamp,source='local',variants=variants)))


def _five_groups(day,end,data,source):
    groups={}
    for hm in hour_chart.FIVE:
        finish=datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SH)
        if finish>end:
            continue
        labels=[(finish-timedelta(minutes=n)).strftime('%H:%M') for n in range(4,-1,-1)]
        if hm+'c' in data:
            labels.append(hm+'c')
        if not all(data.get(t) for t in labels):
            continue
        parts=[data[t] for t in labels]
        bar=hour_chart.aggregate(parts,source)
        if any(p.get('published_at') for p in parts):
            bar.update(published_candles.provenance(parts))
        stamp=day+' '+hm+':00'
        groups[stamp]=dict(bar,t=stamp,quality='ok',missing_minutes=[],volume_basis='native_lots')
    return groups


def historical_fives(code,day,records,end):
    """Verified floor-labelled tick minutes -> complete five-minute K, shares converted to lots."""
    ticks={}
    for r in records:
        if str(r.get('trade_date'))!=day or r.get('code')!=code:
            continue
        t=r['minute'].astimezone(SH)
        src=r['source_at'].astimezone(SH)
        if t.date().isoformat()!=day or t>end or src>end or src.replace(second=0,microsecond=0)!=t:
            continue
        if t.time() in (time(11,30),time(15)):
            label=t.strftime('%H:%M')+'c'
        elif time(9,30)<=t.time()<time(11,30) or time(13)<=t.time()<time(15):
            label=(t+timedelta(minutes=1)).strftime('%H:%M')
        else:
            continue
        if label in ticks or r['quality']!='verified' or not r['order_exact']:
            ticks[label]=None
        else:
            ticks[label]=dict(t=t.isoformat(),o=r['open'],h=r['high'],l=r['low'],c=r['close'],pc=None,
                              v=float(r['volume_shares'])/100 if r.get('volume_shares') is not None else None,
                              a=float(r['amount_yuan']) if r.get('amount_yuan') is not None else None,
                              source_api='market_tick_history',volume_basis='native_lots')
    return _five_groups(day,end,ticks,'历史逐笔分钟合成')


def local_native_fives(code,day,now):
    """End-labelled native 1m and floor-labelled historical ticks keep their own unit basis."""
    minutes,_=local_minutes.local_bars(code,[day],'1m')
    native={r['t'][11:16]:r for r in minutes if r.get('source_api') in NATIVE_MINUTES}
    # The session cutoff bounds candles, not receipt time. Later confirmed
    # repairs can complete a historical chart, never an earlier replay.
    end=min(now,datetime.combine(date.fromisoformat(day),time(15),SH))
    published_candles.fill(native,code,day,now)
    ordinary=_five_groups(day,end,native,'本地原生1分钟合成')
    for stamp,bar in published_candles.tail_bars(code,day,now).items():
        current=ordinary.get(stamp)
        if not current and code.startswith('92') and stamp[11:16] in ('11:30','15:00'):
            ordinary[stamp]=bar
        elif current and None in (current.get('v'),current.get('a')) and all(
                bar[k]==current[k] for k in ('o','h','l','c')):
            # Keep the whole native record. Never spread its volume across minutes.
            ordinary[stamp]=bar
    tick_file=archive_path(date.fromisoformat(day)).parent.parent/'ticks'/day/'minute.parquet'
    if tick_file.is_file():
        records=minute_range(code,day,day,root=tick_file.parents[2],layout='ticks')
        return {**historical_fives(code,day,records,end),**ordinary}
    return ordinary


def _adjust_sample(row):
    clean=dict(row)
    # A closed time window may still have missing observations. Preserve the
    # original gate evidence and mark incomplete chart candles explicitly.
    trace=row.get('data_bucket') or {}
    sources=list(dict.fromkeys(p['source'] for p in trace.get('points',[]) if p.get('source')))
    if sources:
        clean['sample_sources']=sources
    clean.update(a=row.get('amount'),pc=row.get('pc'),
                 complete=bool(row.get('complete',True) and row.get('quality')=='ok' and not row.get('missing_minutes')),
                 source=row.get('source') or 'wb_market_minute',price_kind=row.get('price_kind') or
                 ('native_1m' if row.get('source')=='calibrated_1m' else 'sampled_quote_ohlc'))
    return clean


def _chart_counters(clean, dots):
    """A price from a later tick must not splice a rounded lots counter into an exact pair."""
    for stamp,bar in clean.items():
        if (not bar['complete'] or bar.get('missing_minutes') or bar.get('volume_basis')!='sampled_counter'
                or bar.get('price_kind')!='sampled_quote_ohlc'):
            continue
        end=quote_time(stamp)
        counter=snapshot_curve.turnover(dots,end-timedelta(minutes=5),end)
        if not counter or bar.get('pc') not in (None,counter['counter_base']):
            continue
        bar.update(counter,a=counter['amount'],volume_basis='sampled_counter_lots')
        bar['observed_at']=max(quote_time(bar.get('observed_at')) or end,
                               quote_time(counter['counter_seen'])).isoformat()


async def _five_day(code,day,end,now,*,live=True):
    """One session's five-minute body: warehouse-native first; live sampled quotes
    only for the effective session (historical days never re-read quote samples)."""
    native,sampled=await asyncio.gather(asyncio.to_thread(local_native_fives,code,day,now),
                                         minute_bars.bars5(code,day,now) if live else _no_samples())
    due=set(day+' '+hm+':00' for hm in hour_chart.FIVE if day+' '+hm+':00'<=end.strftime('%Y-%m-%d %H:%M:%S'))
    clean={r['t']:_adjust_sample(r) for r in sampled if r['quality']=='ok' and r['t'] in due}
    if clean and live and day==now.date().isoformat():
        try:
            dots=await asyncio.to_thread(snapshot_curve.read,code,now)
        except (OSError, sqlite3.Error):
            dots={}
        if dots:
            _chart_counters(clean,dots)
    # A floor-labelled 14:59 quote precedes the closing auction result.
    # Retain its price for display only, without suppressing genuine archive
    # lookups or completing an hourly/four-hour candle with that price.
    close=day+' 15:00:00'
    pending=clean.get(close)
    if pending and pending['price_kind']=='sampled_quote_ohlc' and (
            not (at:=quote_time(pending.get('source_at'))) or at < quote_time(close)):
        clean.pop(close)
        pending.update(complete=False,partial=True,closing_pending=True)
    else:
        pending=None
    body=await local_minutes._bars_body(code,[day],5,end,local_five={**clean,**native})
    # Sparse five-minute bars remain visible, but cannot feed completed higher periods.
    items={r['t']:r for r in body['items']}
    if pending:
        items.setdefault(close,pending)
    for r in sampled:
        if r['quality']=='gappy' and r['t'] in due and r['t'] not in items:
            items[r['t']]=_adjust_sample(r)
    body['items']=[items[k] for k in sorted(items)]
    if items and body['gaps']['count']:
        body['status']='partial'
    return body


async def _no_samples():
    return []


async def build_fives(code,day,now,*,sessions=FIVE_SESSIONS):
    """Multi-session 5m window. Historical sessions come from the warehouse only;
    live sampled quotes belong to the effective session. ``sessions=1`` keeps the
    per-day authority used by the hour-window fallback."""
    state,days,_=await local_minutes.window(day,sessions)
    effective=days[-1] if days else day
    end=min(now,datetime.combine(date.fromisoformat(effective),time(15),SH))
    if not days:
        body=await local_minutes._bars_body(code,[],5,end)
        body['status']='calendar_unknown'
        body['session_grid']=HOUR_GRID
        return body
    parts=await asyncio.gather(*(_five_day(code,d,min(now,datetime.combine(date.fromisoformat(d),time(15),SH)),now)
                                 if d==effective else
                                 _five_day(code,d,datetime.combine(date.fromisoformat(d),time(15),SH),now,live=False)
                                 for d in days))
    items={r['t']:r for part in parts for r in part['items']}
    missing=[t for part in parts for t in part['gaps']['missing_times']]
    body=dict(code=code,interval=5,trade_days=days,cutoff=end.isoformat(),adjustment='n',
              note='按交易时段收盘。形成中的K线单列，成交量和成交额沿用源单位。',
              items=[items[k] for k in sorted(items)],gaps=local_minutes._gaps(missing),
              status='missing' if not items else 'partial' if missing else 'ready')
    if state=='unknown':
        body['status']='calendar_unknown'
    elif state=='closed':
        body.update(requested_session='closed',through_day=effective)
    body['session_grid']=HOUR_GRID
    return body


def _usable_for_hour(row):
    if not row.get('complete') or row.get('quality') in ('gappy','unverified','invalid'):
        return False
    source=row.get('source')
    if source in ('wb_market_minute','sampled_calibrated_1m','calibrated_1m') or row.get('price_kind')=='sampled_quote_ohlc':
        return (row.get('quality')=='ok' and row.get('missing_minutes')==[]
                and row.get('v') is not None and row.get('a') is not None)
    if source in ('历史逐笔分钟合成','本地原生1分钟合成') or row.get('published_at'):
        return row.get('v') is not None and row.get('a') is not None
    return True


async def from_fives(code,base):
    days=base['trade_days']
    end=datetime.fromisoformat(base['cutoff'])
    ready={r['t']:r for r in base['items'] if _usable_for_hour(r)}
    native=hour_chart.read_bars(await local_minutes._archive(code,days,60),days,60,end)
    due=end.strftime('%Y-%m-%d %H:%M:%S')
    missing=[d for d in days if any((k:=d+' '+hm+':00')<=due and k not in native for hm in hour_chart.SIXTY)]
    if missing:
        packed,cached=await asyncio.gather(local_minutes._zip_bars(code,missing,60,end),
            asyncio.to_thread(local_minutes._cached_native,code,missing,60,end))
        native={**cached,**packed,**native}
    missing_inputs=[s for d in days for block in hour_chart.HOURS if d+' '+block[-1]+':00' not in native
                    for hm in block if (s:=d+' '+hm+':00')<=due and s not in ready]
    result=hour_chart.build(days,60,end,ready,native)
    result.update(code=code,interval=60,trade_days=days,cutoff=end.isoformat(),adjustment='n',note=base['note'],
                  gaps=local_minutes._gaps(missing_inputs),session_grid=base['session_grid'])
    if base.get('status')=='calendar_unknown':
        result['status']='calendar_unknown'
    return result


def build_hours(code,days,end,fives,native):
    """Completed native hour candles own their block; fives may only fill whole missing blocks.

    The five-minute inputs keep the same quality gate as ``from_fives``: sampled or
    gappy quotes stay visible on the 5m chart but never forge a completed hour.
    """
    cutoff=end.strftime('%Y-%m-%d %H:%M:%S')
    ready={t:r for t,r in fives.items() if _usable_for_hour(r)}
    missing_inputs=[s for d in days for block in hour_chart.HOURS if d+' '+block[-1]+':00' not in native
                    for hm in block if (s:=d+' '+hm+':00')<=cutoff and s not in ready]
    result=hour_chart.build(days,60,end,ready,native)
    result.update(code=code,interval=60,trade_days=days,cutoff=end.isoformat(),adjustment='n',
                  note='按交易时段收盘。形成中的K线单列，成交量和成交额沿用源单位。',
                  gaps=local_minutes._gaps(missing_inputs),session_grid=HOUR_GRID)
    return result


async def _hour_window(code,day,now,period):
    """Multi-day 1h/4h body built entirely from local evidence; the read path never pulls."""
    state,days,_=await local_minutes.window(day,HOUR_SESSIONS)
    if not days:
        end=min(now,datetime.combine(date.fromisoformat(day),time(15),SH))
        body=dict(code=code,interval=60 if period=='1h' else 240,trade_days=[],cutoff=end.isoformat(),
                  adjustment='n',note='按交易时段收盘。',status='calendar_unknown',
                  **hour_chart.build([],60 if period=='1h' else 240,end,{},{}),
                  gaps=local_minutes._gaps([]),session_grid=HOUR_GRID)
        return body
    effective=days[-1]
    end=min(now,datetime.combine(date.fromisoformat(effective),time(15),SH))
    cutoff=end.strftime('%Y-%m-%d %H:%M:%S')
    native=hour_chart.read_bars(await local_minutes._archive(code,days,60),days,60,end)
    warehouse,_=await asyncio.to_thread(local_minutes.local_bars,code,days,'60m')
    native={**hour_chart.read_bars(warehouse,days,60,end),**native}
    missing_native=[d for d in days if any((k:=d+' '+hm+':00')<=cutoff and k not in native for hm in hour_chart.SIXTY)]
    if missing_native:
        packed,cached=await asyncio.gather(local_minutes._zip_bars(code,missing_native,60,end),
            asyncio.to_thread(local_minutes._cached_native,code,missing_native,60,end))
        native={**cached,**packed,**native}
    need=[d for d in days if any(d+' '+g[0]+':00'<=cutoff and d+' '+g[-1]+':00' not in native for g in hour_chart.HOURS)]
    # build_fives remains the per-day five-minute authority (1m warehouse, ticks,
    # samples, native archives); only days without complete native hours need it.
    fives={}
    if need:
        bases=await asyncio.gather(*(build_fives(code,d,now,sessions=1)
                                     for d in need))
        for base in bases:
            fives.update((r['t'],r) for r in base['items'])
    body=build_hours(code,days,end,fives,native)
    if period=='4h':
        body=local_minutes._four_hours(body)
        body['session_grid']=HOUR_GRID
    if state=='unknown':
        body['status']='calendar_unknown'
    elif state=='closed':
        body.update(requested_session='closed',through_day=effective)
    return body


async def _session(code,day,period,view,now,*,enqueue):
    from app.chart_feed.local_daily import local_daily
    from app.chart_feed.period_cache import deliver
    check_code(code)
    check_day(day)
    if period not in CALENDAR|{'5m','1h','4h'}:
        raise ValueError('未知行情周期')
    variant=('f.'+view if period in CALENDAR else 'n')
    gen=await revision(code,day,period,view,now)
    path=_location(code,day,period)
    cached=await asyncio.to_thread(_read,path,variant,gen)
    if cached is not None:
        if enqueue and period not in CALENDAR and cached['gaps']['missing_times']:
            await register_repairs(code,day,cached['gaps']['missing_times'],days=cached.get('trade_days'))
        return deliver(cached,day,now,stamp=cached['built_at'])
    if period in CALENDAR:
        body=await local_daily(code,day,period,view,now)
        for row in body['items']:
            if not row.get('source'):
                row['source']=body.get('source_kind') or '本地日线'
    else:
        if period=='5m':
            body=await build_fives(code,day,now)
        else:
            body=await _hour_window(code,day,now,period)
        if enqueue and body['gaps']['missing_times']:
            await register_repairs(code,day,body['gaps']['missing_times'],days=body.get('trade_days'))
    body['built_at']=now.isoformat()
    await asyncio.to_thread(_save,path,variant,gen,body,body['built_at'])
    return deliver(body,day,now,stamp=body['built_at'])


_recent_display=OrderedDict()


async def _previous_complete(code,day,period,view,now):
    _,sessions,_=await local_minutes.window(day,6)
    for previous_day in reversed(sessions):
        if previous_day>=day:
            continue
        previous=await _session(code,previous_day,period,view,now,enqueue=False)
        prior=[r for r in previous['items'] if r.get('complete') and r['t'][:10]==previous_day]
        if prior:
            return dict(day=previous_day,display_only=True,source='local',items=prior,status='partial')


async def _display_context(code,day,period,view,now):
    from app.chart_feed.period_cache import snapshot_flight
    key=(str(_location(code,day,period)),view)
    cached=_recent_display.get(key)
    if cached and cached[0]>monotonic():
        return True,cached[1]

    async def find():
        result=await _previous_complete(code,day,period,view,now)
        _recent_display[key]=monotonic()+15,result
        _recent_display.move_to_end(key)
        if len(_recent_display)>256:
            _recent_display.popitem(last=False)
        return result

    # A slow archive drive never holds up the current-day panel. The shared worker continues locally.
    task=snapshot_flight(('display-history',*key),find)
    done,_=await asyncio.wait([task],timeout=.040)
    return (True,task.result()) if done else (False,None)


async def resolve(code,day,period,view,now,*,enqueue):
    body=await _session(code,day,period,view,now,enqueue=enqueue)
    if period=='day':
        from app.services.viewed_quote import daily_forming
        result=await daily_forming(body,code,day,view,now)
        if enqueue and not result.get('archive_selected') and (
            result.get('history_archive') or not result.get('items') or result['gaps']['missing_days']
        ):
            from app.services.chart_history_priority import request
            try:
                result['history_repair']=await asyncio.to_thread(request,code,now.date().isoformat())
            except OSError:
                result['history_repair']={'state':'unavailable'}
        return result
    if period not in ('1h','4h'):
        return body
    body['current_count']=sum(row['t'][:10]==day for row in body['items'])
    if period=='4h':
        body['forming_count']=int(bool(body.get('forming') and body['forming']['asof'][:10]==day))
        body['display_count']=body['current_count']+body['forming_count']
    # The multi-session window renders its own history: prior completed candles stay
    # in items and only the requested session keeps its own counts and gaps.
    if body.get('requested_session')=='closed' or (body['trade_days'] and body['trade_days'][-1]<day):
        body['requested_session']='closed'
        if not body['items'] and not body.get('forming'):
            body.update(forming=None,expected_count=0,status='closed',
                        missing_times=[],forming_missing_times=[],gaps=local_minutes._gaps([]))
            body['cache'].update(bars=0,missing_days=[],hit=True)
        return body
    if (body['items'] or body.get('forming') or body.get('status')=='calendar_unknown'):
        return body
    finished,history=await _display_context(code,day,period,view,now)
    if history:
        reason=('所选日期休市' if body['status']=='closed' else
                '所选日数据有缺口' if body['gaps']['count'] else '所选日尚未收线')
        body['display_history']=dict(history,reason=reason)
        if body['gaps']['count']:
            body['status']='partial'
    elif not finished:
        body.update(history_pending=True,retry_after=1)
    return body


def _gap_slots(code,day,missing,consume=None,registered=None):
    directory=PeriodStore().root/check_code(code)/'5m'
    path=directory/('.gaps-'+check_day(day)+'.json')
    directory.mkdir(parents=True,exist_ok=True)
    with _write_lock(path.with_suffix('.lock')):
        try:
            state=json.loads(path.read_bytes())
        except FileNotFoundError:
            state=dict(windows=[],attempts=0)
        allowed=state['windows']
        done=state.setdefault('registered',[])
        changed=False
        if registered is not None:
            if registered not in done:
                done.append(registered)
                changed=True
        elif consume is not None:
            if consume not in allowed or state['attempts']>=2:
                return False
            state['attempts']+=1
            changed=True
        else:
            for t in sorted(set(missing)):
                if t not in allowed and len(allowed)<2:
                    allowed.append(t)
                    changed=True
        if changed:
            with _replacement(path) as stream:
                stream.write(to_json(state))
        return True if consume is not None else [t for t in allowed if t in missing and t not in done]


def gap_request(api,params):
    return (api=='kline_history' and str(params.get('interval'))=='5' and params.get('cq')=='n'
            and params.get('st')==params.get('et') and len(str(params.get('st','')))==14 and params.get('lt')==1)


async def reserve_attempt(params):
    t=datetime.strptime(params['st'],'%Y%m%d%H%M%S')
    return await asyncio.to_thread(_gap_slots,params['full_code'].split('.')[0],
                                  t.date().isoformat(),[],t.strftime('%Y-%m-%d %H:%M:%S'))


async def register_repairs(code,day,times,*,days=None):
    from app.datahub.service import get
    if hour_chart.kline_market(code)[0]!='kline_history':
        return
    allowed=set(days or [day])
    missing=[t for t in times if t[:10] in allowed and t[11:16] in hour_chart.FIVE]
    if not missing:
        return
    # Each session keeps its own bounded gap budget; a multi-day window never
    # spends one day's allowance on another day's holes.
    for gap_day in sorted({t[:10] for t in missing}):
        day_missing=[t for t in missing if t[:10]==gap_day]
        for t in await asyncio.to_thread(_gap_slots,code,gap_day,day_missing):
            target=t.replace('-','').replace(':','').replace(' ','')
            result=await get('kline_history',day=gap_day,full_code=code,interval='5',cq='n',st=target,et=target,lt=1)
            if result['status']=='ready':
                from app.datahub.service import resource
                r=resource('kline_history',gap_day,dict(full_code=code,interval='5',cq='n',st=target,et=target,lt=1))
                await publish_five(r,result['data'])
            await asyncio.to_thread(_gap_slots,code,gap_day,[],registered=t)


async def publish_five(r,rows):
    stamp=datetime.strptime(r.params['st'],'%Y%m%d%H%M%S').replace(tzinfo=SH)
    code=r.params['full_code'].split('.')[0]
    key=stamp.strftime('%Y-%m-%d %H:%M:%S')
    parsed=hour_chart.read_bars(rows,[r.day],5,stamp)
    bar=parsed.get(key)
    if not bar:
        raise ValueError('未收到指定缺口的5分钟K线')
    lots=verified_lots([bar])
    normalized=dict(code=code,date=r.day,time=key,frequency='5m',source='kline_history',
                    open=bar['o'],high=bar['h'],low=bar['l'],close=bar['c'],
                    previous_close=None,volume_lots=bar['v'] if lots else None,amount_yuan=bar['a'] if lots else None)
    batch=BarBatch(code,'5m',[normalized],dict(observed_at=datetime.now(SH).isoformat(),warnings=[]))
    store=ParquetStore()
    await asyncio.to_thread(store.upsert,batch,missing_only=True)
    saved=await asyncio.to_thread(store.read_frequency,code,r.day,'5m')
    if not any(row['time']==key for row in saved):
        raise ValueError('缺口5分钟K线未写入本地基础仓')
