"""Chart-only market samples, native calibrations and trade aggregates."""
import asyncio
import logging
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache
from math import isfinite

import pyarrow.parquet as pq
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.liangmai.bar_units import verified_lots, sampled_delta, snapshot_lots
from app.services import quote_calibrate, merge_sources
from app.services.data_evidence import SH, quote_time
from app.services.market_minute_archive import archive_path, archive_schema
from . import snapshot_curve
from .models import BarBatch, check_code, check_day
from .validation import eligible_times, finite

log = logging.getLogger(__name__)
SAMPLE = 'market_snapshot_all'
TICKS = 'market_tick_history'
VIEWED = {'market_quote_multi', 'market_quote'}
CALIBRATED = 'calibrated_1m'
NATIVE_MINUTES = {'kline_vip_history','kline_history','kline_latest','market_bj_kline'}


def value(raw):
    if raw is None:
        return None
    n = float(raw)
    return n if isfinite(n) else None


def _counter(raw):
    """The snapshot's day-to-date volume counter, absent on quote-only rows."""
    try:
        return value(raw['volume'])
    except (KeyError, IndexError, TypeError):
        return None


def _minutes_apart(first, second):
    from datetime import datetime as _dt
    a, b = _dt.strptime(first, '%H:%M'), _dt.strptime(second, '%H:%M')
    return int((b - a).total_seconds() // 60)


def sample_counter_volumes(rows, dots=None):
    """Per-minute volume from two adjacent cumulative snapshots, in lots.

    Only an adjacent minute whose two counters both carry an identified scale is
    exposed. OHLC stays missing: one snapshot per minute is a price point, not a
    candle. Everything else remains unavailable rather than invented.
    """
    minutes = sorted(hm for hm, r in rows.items() if r.get('price_kind') == 'sampled_quote')
    lots = {hm: snapshot_lots(rows[hm].get('close'), rows[hm].get('_cum_volume'),
                              rows[hm].get('cumulative_amount_yuan')) for hm in minutes}
    for first, second in zip(minutes, minutes[1:]):
        if _minutes_apart(first, second) != 1:
            continue
        before, after = rows[first], rows[second]
        if dots and second in dots and dots[second].get('counter_lots') is not None:
            at=quote_time(after['time'])
            pair=snapshot_curve.turnover(dots,at,at+timedelta(minutes=1))
            if pair and all(r.get('previous_close')==pair['counter_base'] for r in (before,after)):
                # Preserve the independent price and receipt clocks. Only the
                # volume/amount leg uses the same-source high precision pair.
                qty,amt=pair.pop('v'),pair.pop('amount')
                after.update(volume_lots=qty,amount_yuan=amt,volume_basis='sampled_counter_lots',**pair)
                after['observed_at']=max(quote_time(after['observed_at']),quote_time(pair['counter_seen'])).isoformat()
                continue
        if lots[first] is None or lots[second] is None:
            continue
        amount = after['cumulative_amount_yuan'] - before['cumulative_amount_yuan']
        volume = sampled_delta(lots[first], lots[second], amount)
        if volume is None:
            continue
        after.update(volume_lots=round(volume, 2), amount_yuan=round(amount, 2),
                     volume_basis='sampled_counter_lots')
    for row in rows.values():
        row.pop('_cum_volume', None)


async def _recent(code, days, now):
    async with engine.connect() as conn:
        return (await conn.execute(text("""
            SELECT code,trade_date,minute,price,prev_close,volume,amount,quality,source_at,observed_at,batch_id
            FROM v_minute_ok WHERE code=:code AND trade_date=ANY(CAST(:days AS date[]))
              AND price>0 AND source_at<=:now AND observed_at<=:now
            ORDER BY trade_date,minute
        """), dict(code=code, days=days, now=now))).mappings().all()


async def _viewed(code, day, now):
    """Only receipts archived by viewed_quote, never auction polling or quote API calls."""
    async with engine.connect() as conn:
        return (await conn.execute(text("""
            SELECT code,trade_date,quote_at,observed_at,price,prev_close,source
            FROM wb_quote_observations WHERE code=:code AND trade_date=:day
              AND source IN ('market_quote_multi','market_quote')
              AND quote_at<=:now AND observed_at<=:now
              AND observed_at BETWEEN quote_at AND quote_at + interval '20 seconds'
              AND price>0 AND prev_close>0
            ORDER BY quote_at
        """), dict(code=code, day=day, now=now))).mappings().all()


async def _backfill(code, days, now):
    """Public 1m hole fills (quality='backfill' with measured OHLC). Never vendor rows."""
    async with engine.connect() as conn:
        return (await conn.execute(text("""
            SELECT code,trade_date,minute,open,high,low,price,volume,amount,source_at,observed_at,batch_id
            FROM wb_market_minute WHERE code=:code AND trade_date=ANY(CAST(:days AS date[]))
              AND quality='backfill' AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL
              AND price>0 AND source_at<=:now AND observed_at<=:now
            ORDER BY trade_date,minute
        """), dict(code=code, days=days, now=now))).mappings().all()


# batch_id is the only source marker on wb_market_minute (no source column).
# Both public legs store the same left-label/close-label convention; the batch
# decides which upstream name a filled chart row carries.
BACKFILL_SOURCES = {'sina1m': 'sina_kline_1m', 'youzi1m': 'youzi_xmin_1m'}


def _backfill_row(raw, now):
    """Public 1m hole fills kept in the table's backfill convention: `minute`
    is the left label, `source_at` is the exchange close label (= minute+1m).
    The chart row is published at that close label to match vendor candles."""
    source_at, seen = raw['source_at'].astimezone(SH), raw['observed_at'].astimezone(SH)
    left = raw['minute'].astimezone(SH)
    end = left + timedelta(minutes=1)
    if (left.date() != raw['trade_date'] or end > now
            or source_at != end or source_at > seen or seen > now):
        return None
    o, h, l, c = (value(raw[k]) for k in ('open', 'high', 'low', 'price'))
    if o is None or h is None or l is None or c is None:
        return None
    if not (o > 0 and 0 < l <= min(o, c) <= max(o, c) <= h):
        return None
    lots, amount = value(raw['volume']), value(raw['amount'])
    if lots==amount==0 and h!=l:
        return None
    if lots is None or amount is None or lots < 0 or amount < 0:
        lots = amount = None
    source = BACKFILL_SOURCES.get(raw.get('batch_id'), 'sina_kline_1m')
    return dict(code=raw['code'], date=end.date().isoformat(), frequency='1m',
                time=end.strftime('%Y-%m-%d %H:%M:00'), source=source,
                source_at=source_at.isoformat(), observed_at=seen.isoformat(),
                price_kind='public_minute', quality='backfill', src=source.split('_')[0],
                open=o, high=h, low=l, close=c, volume_lots=lots, amount_yuan=amount,
                previous_close=None, cumulative_amount_yuan=None,
                cumulative_volume_lots=None, avg_price=None)


async def _optional(read):
    try:
        return await read
    except (OSError, sqlite3.Error, SQLAlchemyError, ValueError, TimeoutError) as exc:
        log.warning('本机分时补充数据暂不可读 (%s)', type(exc).__name__)
        return {}


def _add_live(rows, code, now, allowed, quotes, bars):
    """Keep the actual source and receipt clocks. A quote is never an OHLC bar."""
    day = now.date()
    for raw in quotes:
        stamp, seen = quote_time(raw['quote_at']), quote_time(raw['observed_at'])
        if (raw['code'] != code or raw['trade_date'] != day or raw['source'] not in VIEWED
                or not stamp or not seen or stamp.date() != day or not stamp <= seen <= now
                or (seen-stamp).total_seconds() > 20 or (finite(raw['prev_close']) or 0) <= 0):
            continue
        hm = stamp.strftime('%H:%M')
        if hm not in allowed or (hm in ('11:30', '15:00') and (stamp.second or stamp.microsecond)):
            continue
        existing = rows.get(hm)
        if existing and (existing['source'] == TICKS or existing['source_at'] >= stamp.isoformat()):
            continue
        row = _chart_row(dict(raw, minute=stamp.replace(second=0, microsecond=0),
                              source_at=stamp, observed_at=seen, quality='ok', amount=None), SAMPLE, now)
        if row:
            # A viewed quote only carries a price. Keep the snapshot's day-to-date
            # counters for this minute so the counter difference still has a base.
            if existing and existing.get('price_kind') == 'sampled_quote':
                for key in ('cumulative_amount_yuan', '_cum_volume', 'cumulative_volume_lots'):
                    if existing.get(key) is not None:
                        row[key] = existing[key]
            rows[hm] = {**row, 'source':raw['source']}

    # Calibrated candles already have exchange end labels. Do not shift or
    # derive their OHLCV from a sampled price, day totals or a previous minute.
    for bar in bars:
        stamp, seen = quote_time(bar.get('source_at')), quote_time(bar.get('observed_at'))
        if (bar.get('code',code) != code or bar.get('quality') != 'calibrated'
                or str(bar.get('source')).removeprefix('local_parquet:') not in NATIVE_MINUTES
                or not stamp or not seen or stamp.date() != day
                or not stamp <= seen <= now or stamp.second or stamp.microsecond
                or quote_time(bar.get('t')) != stamp):
            continue
        hm = stamp.strftime('%H:%M')
        if hm == '09:30' or hm not in allowed:
            continue
        o,h,l,c,v,a = (finite(bar.get(k)) for k in ('o','h','l','c','v','amount'))
        if None in (o,h,l,c) or not 0 < l <= min(o,c) <= max(o,c) <= h:
            continue
        if v is None or a is None or v < 0 or a < 0 or (v == 0) != (a == 0):
            v = a = None
        old = rows.get(hm, {})
        if old.get('price_kind') == CALIBRATED and old['observed_at'] >= seen.isoformat():
            continue
        rows[hm] = dict(code=code, date=day.isoformat(), frequency='1m',
                        time=stamp.strftime('%Y-%m-%d %H:%M:00'), source=bar['source'],
                        source_at=stamp.isoformat(), observed_at=seen.isoformat(),
                        src='liangmai', price_kind=CALIBRATED, quality='calibrated', previous_close=old.get('previous_close'),
                        open=o, high=h, low=l, close=c, volume_lots=v, amount_yuan=a,
                        cumulative_amount_yuan=None, cumulative_volume_lots=None, avg_price=None)


@lru_cache(maxsize=64)
def _file_rows(path, revision, code, day, kind):
    # Each immutable revision gets its own cache entry, including atomic replacements.
    pf = pq.ParquetFile(path)
    schema = pf.schema_arrow
    if kind == SAMPLE:
        if not schema.equals(archive_schema(), check_metadata=True):
            raise ValueError('全市场采样归档版本不匹配')
        columns = ['code','trade_date','minute','price','prev_close','amount','quality','source_at','observed_at']
    else:
        metadata = schema.metadata or {}
        if metadata.get(b'dataset') != b'market_tick_history' or metadata.get(b'schema_version') != b'1' or metadata.get(b'adjustment')!=b'n':
            raise ValueError('逐笔归档版本不匹配')
        columns = ['code','trade_date','minute','open','high','low','close','volume_shares',
                   'amount_yuan','source_at','observed_at','order_exact','quality']
    from app.datahub.parquet_query import minute_range
    base=path.parent.parent if kind==SAMPLE else path.parent.parent.parent
    return minute_range(code,day.isoformat(),day.isoformat(),root=base,layout='sample' if kind==SAMPLE else 'ticks')


def _archives(code, days, absent):
    result = {}
    for d in days:
        sample = archive_path(d)
        sources = [(TICKS, sample.parent.parent/'ticks'/d.isoformat()/'minute.parquet')]
        if d in absent:
            sources.insert(0,(SAMPLE,sample))
        for kind, path in sources:
            try:
                st = path.stat()
                result[d,kind] = _file_rows(path,(st.st_ino,st.st_mtime_ns,st.st_size),code,d,kind)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                log.warning('分钟归档无法核验 %s/%s (%s)',d,kind,type(exc).__name__)
    return result


def _chart_row(raw, kind, now):
    source_at, seen = raw['source_at'].astimezone(SH), raw['observed_at'].astimezone(SH)
    minute = raw['minute'].astimezone(SH)
    if (minute.date()!=raw['trade_date'] or source_at.replace(second=0,microsecond=0)!=minute
            or source_at>seen or seen>now):
        return None
    price = value(raw['price'] if kind==SAMPLE else raw['close'])
    if price is None or price<=0:
        return None
    sample = kind == SAMPLE
    # Snapshot quotes contain day-to-date counters and sampled extrema. Neither
    # describes an exchange minute candle. Only expose an observed price point.
    # Tick files contain real trades grouped by *floor* minute; report their label.
    row = dict(code=raw['code'],date=minute.date().isoformat(),frequency='1m',
               time=minute.strftime('%Y-%m-%d %H:%M:00'),source=kind,
               source_at=source_at.isoformat(),observed_at=seen.isoformat(),close=price,repeat_lag_seconds=0,
               price_kind='sampled_quote' if sample else 'trade_aggregate',
               open=None,high=None,low=None,amount_yuan=None,volume_lots=None,
               previous_close=None,cumulative_amount_yuan=None,cumulative_volume_lots=None,avg_price=None)
    if sample:
        if raw['quality']!='ok':
            return None
        if (raw.get('batch_id') or '').startswith('yz:'):
            row.update(source=snapshot_curve.API, src='youzi')
        row.update(previous_close=value(raw['prev_close']),cumulative_amount_yuan=value(raw['amount']),
                   _cum_volume=_counter(raw))
    else:
        o,h,l = (value(raw[k]) for k in ('open','high','low'))
        if None in (o,h,l) or not 0<l<=min(o,price)<=max(o,price)<=h:
            return None
        if not raw['order_exact']:
            # No recoverable closing price from differently priced same-second prints.
            return None
        verified = raw['quality']=='verified'
        # Chart axes use exchange end labels. A 13:00 floored trade bucket
        # belongs to 13:01. Exact session-boundary prints join the closing minute.
        label = minute if minute.strftime('%H:%M') in ('11:30','15:00') else minute+timedelta(minutes=1)
        if minute.strftime('%H:%M') < '09:30' or label>now:
            return None
        row.update(quality=raw['quality'],bucket_start=minute.isoformat(),time=label.strftime('%Y-%m-%d %H:%M:00'))
        shares = value(raw['volume_shares']) if verified else None
        row.update(open=o,high=h,low=l,amount_yuan=value(raw['amount_yuan']) if verified else None,
                   volume_lots=shares/100 if shares is not None and shares>=0 else None)
    return row


def confirmed_odd_lot(bar, alternate):
    """Only substitute an entire matching candle, never derive size from money."""
    if (bar.get('source')!='youzi_xmin_1m' or bar.get('src')!='youzi'
            or bar.get('volume_lots') is not None or not (bar.get('amount_yuan') or 0)>0
            or alternate.get('src')!='sina' or alternate.get('source')!='sina_kline_1m'
            or any(bar.get(k)!=alternate.get(k) for k in ('symbol','ts','adjust',*merge_sources.PRICES))
            or bar['ts'][11:16]=='09:31'):
        return False
    shares=(alternate.get('volume_lots') or 0)*100
    amount=alternate.get('amount_yuan') or 0
    return (0<shares<=50 and abs(shares-round(shares))<1e-6 and amount>0
            and abs(amount-bar['amount_yuan'])<=1
            and bar['low']-.011 <= amount/shares <= bar['high']+.011)


def chart_minutes(code, day, now):
    rows=[r for r in merge_sources.read_bars(day,code,as_of=now)
          if not (r.get('amount_yuan')==r.get('volume_lots')==0 and r['high']!=r['low'])]
    # XMIN rounds some sub-half-lot executions to 0 lots yet reports turnover.
    # Use only independent, already received same-minute prints on the chart.
    if any(b['src']=='youzi' and b.get('volume_lots') is None for b in rows):
        alternatives={r['ts']:r for r in merge_sources.read_bars(day,code,as_of=now,source='sina')}
        return [dict(alternatives[r['ts']],confirmed_odd_lot=True)
                if r['ts'] in alternatives and confirmed_odd_lot(r,alternatives[r['ts']]) else r
                for r in rows]
    return rows


def _merged(code, days, now):
    """Published candles only. A cutoff never sees a later source upgrade."""
    return [r for d in days for r in chart_minutes(code,d,now)]


def _merged_row(bar):
    native = bar['src']=='liangmai'
    return dict(**bar, date=bar['ts'][:10], frequency='1m', time=bar['ts'],
                source_at=quote_time(bar['ts']).isoformat(), observed_at=bar['fetched_at'],
                price_kind=CALIBRATED if native else 'public_minute', previous_close=None,
                cumulative_amount_yuan=None, cumulative_volume_lots=None, avg_price=None)


def prefer_published_minute(prior, bar, now, *, previous=None):
    """Display only. Replace a past sampled dot with a complete, dated XMIN
    candle. Never splice a different minute's volume into a live quote."""
    if not prior:
        return True
    if prior.get('source') == TICKS:
        return False
    if bar['src']=='liangmai':
        return (prior.get('price_kind')!=CALIBRATED
                or quote_time(prior['observed_at'])<quote_time(bar['fetched_at']))
    supported=(bar['src']=='youzi' and bar.get('source')==BACKFILL_SOURCES['youzi1m']
               or bar['src']=='sina' and bar.get('source')=='sina_kline_1m' and bar.get('confirmed_odd_lot'))
    if (not supported
            or bar.get('code')!=prior.get('code') or bar['ts']!=prior.get('time')):
        return False
    if prior.get('price_kind')==CALIBRATED:
        # Replace the whole displayed candle only on exact four-price agreement.
        # Never promote a public observation to a calibrated trading receipt.
        if (None not in (prior.get('volume_lots'),prior.get('amount_yuan'))
                or any(prior.get(k)!=bar[k] for k in merge_sources.PRICES)):
            return False
    elif prior.get('price_kind')!='sampled_quote':
        return False
    end,seen = quote_time(bar['ts']),quote_time(bar['fetched_at'])
    if not end or not seen or not end <= seen <= now or end>=now.replace(second=0,microsecond=0):
        return False
    if (bar['volume_lots'],bar['amount_yuan']) == (0,0):
        # No-trade minute from the settled native feed, never an inferred zero.
        if bar['high']!=bar['low']:
            return False
        if bar['close']==prior.get('close'):
            return True
        # Snapshot labels truncate seconds. A tick at 10:46:40 belongs AFTER
        # the 10:46:00 close. Allow a flat XMIN only if the preceding real
        # candle corroborates the price. Never shift or create a sample.
        tick=quote_time(prior.get('source_at'))
        return bool(prior.get('price_kind')=='sampled_quote' and tick
                    and end < tick < end+timedelta(minutes=1) and previous
                    and previous.get('code')==bar['code']
                    and previous.get('price_kind') in (CALIBRATED, 'public_minute')
                    and quote_time(previous.get('time'))==end-timedelta(minutes=1)
                    and previous.get('close')==bar['close'])
    return verified_lots([dict(v=bar['volume_lots'],a=bar['amount_yuan'],h=bar['high'],l=bar['low'])])


async def read_market_minutes(code, days, now):
    """Supplement only today's chart. Archived sessions keep their existing read path."""
    check_code(code)
    dates = sorted({date.fromisoformat(check_day(d)) for d in days if d<=now.date().isoformat()})
    if not dates:
        return {}
    today = now.date()
    live = today in dates and now.strftime('%H:%M') >= '09:30'
    if live:
        recent, viewed, calibrated, dots = await asyncio.gather(
            _optional(_recent(code, dates, now)), _optional(_viewed(code, today, now)),
            _optional(quote_calibrate.read_minutes([code], today.isoformat(), now)),
            _optional(asyncio.to_thread(snapshot_curve.read, code, now)))
    else:
        recent = await _optional(_recent(code, dates, now))
    disk = await asyncio.to_thread(_archives,code,dates,set(dates)-{r['trade_date'] for r in recent})
    # Trade aggregates have measured OHLC. Same-day quotes still supply the
    # session baseline if the tick archive did not record previous close.
    allowed = {d.isoformat():set(eligible_times(d.isoformat(),"1m",now)) for d in dates}
    out = defaultdict(dict)
    afternoon_start = {}
    for kind,rows in [(SAMPLE,recent),*[(k,rs) for (_,k),rs in disk.items()]]:
        for raw in rows:
            row = _chart_row(raw,kind,now)
            if row is None:
                continue
            hm = row['time'][11:16]
            if hm=='13:00' and kind==SAMPLE and row['code']==code and '13:01' in allowed.get(row['date'], ()):
                afternoon_start[row['date']]=row
                continue
            if row['code'] != code or hm not in allowed.get(row['date'], ()):
                continue
            current = out[row['date']].get(hm)
            if current and current['source']==TICKS and kind==TICKS:
                # Only 11:29/11:30 and 14:59/15:00 can share an end label.
                first,last = sorted((current,row),key=lambda item:item['source_at'])
                row = {**last,'open':first['open'],'high':max(first['high'],last['high']),
                       'low':min(first['low'],last['low']),'bucket_start':first['bucket_start'],
                       'observed_at':max(first['observed_at'],last['observed_at']),
                       'quality':'verified' if first['quality']==last['quality']=='verified' else 'unverified'}
                for field in ('amount_yuan','volume_lots'):
                    row[field] = first[field]+last[field] if None not in (first[field],last[field]) else None
            if current and row['previous_close'] is None:
                row['previous_close'] = current['previous_close']
            out[row['date']][hm] = row
    if live and (viewed or calibrated.get(code)):
        key = today.isoformat()
        _add_live(out[key], code, now, allowed[key], viewed, calibrated.get(code, ()))
        if not out[key]:
            del out[key]
    # A real completed candle can replace a past sample on the chart only.
    merged, holes = await asyncio.gather(
        _optional(asyncio.to_thread(_merged,code,dates,now)),
        _optional(_backfill(code,dates,now)))
    # Use the selected source before the old first-writer-only PG fallback.
    # A public candle never upgrades an official sample into a native candle.
    for bar in merged:
        row = _merged_row(bar)
        hm, day = row['time'][11:16], row['date']
        if row['code'] != code or hm not in allowed.get(day, ()):
            continue
        prior = out[day].get(hm)
        if prior:
            previous=None
            if (bar['volume_lots'],bar['amount_yuan'])==(0,0):
                previous=out[day].get((quote_time(bar['ts'])-timedelta(minutes=1)).strftime('%H:%M'))
            if not prefer_published_minute(prior,bar,now,previous=previous):
                continue
            row['previous_close'] = prior.get('previous_close')
        out[day][hm] = row
    if live:
        current = out.get(today.isoformat(),{})
        needs_qty = {hm for hm,row in current.items() if row.get('price_kind')==CALIBRATED
                     and None in (row.get('volume_lots'),row.get('amount_yuan'))}
        if needs_qty:
            alternatives = await _optional(asyncio.to_thread(
                merge_sources.read_bars,today,code,as_of=now,source='youzi'))
            for bar in alternatives:
                hm = bar['ts'][11:16]
                if hm in needs_qty and prefer_published_minute(current[hm],bar,now):
                    current[hm] = {**_merged_row(bar),'previous_close':current[hm].get('previous_close')}
    for raw in holes or ():
        row = _backfill_row(raw, now)
        if row is None:
            continue
        hm = row['time'][11:16]
        if row['code'] != code or hm not in allowed.get(row['date'], ()) or hm in out[row['date']]:
            continue
        out[row['date']][hm] = row
    if live and dots:
        # Never use a cumulative day counter as the minute amount.
        current = out[today.isoformat()]
        for hm, dot in dots.items():
            if hm=='13:00':
                prior=afternoon_start.get(today.isoformat())
                if '13:01' in allowed[today.isoformat()] and (
                        not prior or quote_time(dot['source_at'])>quote_time(prior['source_at'])):
                    afternoon_start[today.isoformat()]=dot
                continue
            previous = current.get(hm)
            if previous is None:
                current[hm] = {k:v for k,v in dot.items() if not k.startswith('counter_')}
            elif previous.get('previous_close') is None and dot.get('previous_close'):
                current[hm] = {**previous, 'previous_close': dot['previous_close']}
    for by_minute in out.values():
        bases = {round(v, 6) for r in by_minute.values()
                 if (v := finite(r.get('previous_close'))) and v > 0}
        if len(bases) == 1:
            base = next(iter(bases))
            for r in by_minute.values():
                if r.get('price_kind') == 'public_minute' and r.get('previous_close') is None:
                    r['previous_close'] = base
    for d,by_minute in out.items():
        sample_counter_volumes(by_minute, dots if live and d==today.isoformat() else None)
    # The internal sample is floor-labelled. Render it in the first chart
    # slot only if no real candle or newer quote already owns that slot.
    # Never let this alias become a second counter or a fabricated OHLC.
    for d,first in afternoon_start.items():
        if '13:01' in out[d]:
            continue
        row={k:v for k,v in first.items() if not k.startswith('counter_') and k!='_cum_volume'}
        row.update(time=d+' 13:01:00',bucket_start=d+' 13:00:00')
        if live and d==today.isoformat() and dots:
            at=quote_time(row['bucket_start'])
            pair=snapshot_curve.turnover(dots,at,at+timedelta(minutes=1))
            if pair and row.get('previous_close')==pair['counter_base']:
                row.update(volume_lots=pair.pop('v'),amount_yuan=pair.pop('amount'),
                           volume_basis='sampled_counter_lots',**pair)
                row['observed_at']=max(quote_time(row['observed_at']),quote_time(pair['counter_seen'])).isoformat()
        out[d]['13:01']=row
    return dict(out)


def chart_sources(store, code, day, now):
    """Use both resolutions on live charts; the collector's coverage choice is separate."""
    if day == now.date().isoformat() and hasattr(store, 'intraday_frames'):
        frames = store.intraday_frames(code, day, now=now)
        return frames.get('1m'), frames.get('5m')
    return store.read_intraday(code, day), None


def merge_batch(code, day, native, market, now, *, coarse=None):
    """Prefer measured 1m native bars. Fill only observed prices, never forward-fill gaps."""
    if not market and not (native and coarse):
        return native or coarse
    rows = dict(market or {})
    # The pc cached beside a native minute may predate today's session.
    # Resolve the actual same-session close before replacing any overlapping quote.
    live = day == now.date().isoformat()
    quote_bases = {round(v,6) for r in rows.values()
                   if live and r.get('date') == day and r.get('code') == code
                   and (v := finite(r.get('previous_close'))) and v > 0}
    if native and native.frequency == '5m':
        coarse, native = native, None
    if native:
        for original in native.rows:
            hm = original['time'][11:16]
            base = rows.get(hm,{}).get('previous_close')
            rows[hm] = {**original,'previous_close':original.get('previous_close') or base}
            if original.get('source') in NATIVE_MINUTES:
                rows[hm]['src']='liangmai'
    # A public first minute may already include the opening auction. Never
    # add its turnover to a separate 09:30 print from the native store.
    if rows.get('09:31',{}).get('auction_included') and '09:30' in rows:
        auction=rows['09:30']
        rows['09:30']={**auction,'volume_lots':None,'amount_yuan':None,
                       'volume_basis':'included_in_09:31'}
    if coarse:
        if (not native and rows.keys() <= {r['time'][11:16] for r in coarse.rows}
                and not any(r.get('price_kind') == CALIBRATED for r in rows.values())):
            if quote_bases:
                base=next(iter(quote_bases)) if len(quote_bases)==1 else None
                return BarBatch(code,coarse.frequency,[{**r,'previous_close':base} for r in coarse.rows],
                                dict(coarse.quality))
            return coarse
        for original in coarse.rows:
            hm = original['time'][11:16]
            if hm not in rows:
                # Retain the native endpoint's closing price for the curve. A
                # five-minute bucket's OHLCV cannot be re-labelled as one minute.
                rows[hm] = {**original,'frequency':'1m','input_frequency':'5m','price_kind':'native_close',
                            'open':None,'high':None,'low':None,'amount_yuan':None,'volume_lots':None,
                            'cumulative_amount_yuan':None,'cumulative_volume_lots':None,'avg_price':None}
    expected = eligible_times(day,'1m',now)
    values = [rows[t] for t in expected if t in rows]
    if not values:
        return native or coarse
    # Carry only a verified same-session previous close, never the close of the
    # preceding intraday candle. Retain it when 1m replaces a 5m-only endpoint.
    inputs = [b for b in (native, coarse) if b]
    if live:
        baselines = quote_bases or {round(v,6) for batch in inputs for r in batch.rows
                                    if r.get('date') == day and r.get('code') == code
                                    and (v := finite(r.get('previous_close'))) and v > 0}
        base = next(iter(baselines)) if len(baselines) == 1 else None
        values = [{**r, 'previous_close':base} for r in values]
    missing = [t for t in expected if t not in rows]
    marks = [r['observed_at'] for r in values if r.get('observed_at')]
    marks.extend(b.quality['observed_at'] for b in inputs if b.quality.get('observed_at'))
    quality = dict(date=day,expected=len(expected),observed=len(values),missing_times=missing,
                   warnings=sorted({w for b in inputs for w in b.quality.get('warnings',[])}),as_of=values[-1]['time'],
                   stale=day==now.date().isoformat() and len(expected)>1 and values[-1]['time'][11:16]<expected[-2],
                   observed_at=max(marks),amount_mode='per_row',timezone='Asia/Shanghai',
                   src_youzi=sum(r.get('src')=='youzi' for r in values),
                   src_sina=sum(r.get('src')=='sina' for r in values),
                   sources=sorted({r['source'] for r in values}),status='partial' if missing else 'ready')
    return BarBatch(code,'1m',values,quality)
