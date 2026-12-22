"""Completed A-share five-minute bars reconstructed from observed market snapshots."""
import asyncio
from collections import defaultdict
from datetime import date, datetime, time, timedelta
import os

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number
from app.liangmai.bar_units import verified_lots, sampled_delta, snapshot_lots
from app.services.data_evidence import SH, quote_time

MINUTE = timedelta(minutes=1)
BUCKET = 5 * MINUTE
SESSIONS = ((time(9, 30), time(11, 30)), (time(13), time(15)))


def configured_source():
    source = os.environ.get('GUANMAI_MINUTE_SOURCE', 'snapshot')
    if source not in ('snapshot', 'obs'):
        raise ValueError('GUANMAI_MINUTE_SOURCE must be snapshot or obs')
    return source


def _counter_delta(key, baseline, samples, last_minute):
    # Without the preceding counter or the end-minute observation the bucket's
    # volume is unknown. Never treat a day-to-date total as one bar's volume.
    if baseline is None or samples[-1][0] != last_minute:
        return None
    values = [number(row.get(key)) for row in [baseline, *(r for _, r in samples)]]
    if any(v is None or v < 0 for v in values) or any(b < a for a, b in zip(values, values[1:])):
        return None
    return values[-1] - values[0]


def _valid_points(rows,day,now):
    points = {}
    for row in rows:
        minute = quote_time(row.get('minute'))
        source = quote_time(row.get('source_at'))
        observed = quote_time(row.get('observed_at'))
        if (not minute or not source or not observed or row.get('quality') != 'ok'
                or minute.date() != day or source.replace(second=0, microsecond=0) != minute
                or source > observed or observed > now):
            continue
        prices = [number(row.get(key)) for key in ('open', 'high', 'low', 'price')]
        if any(p is None or p <= 0 for p in prices):
            continue
        o, h, l, c = prices
        if l <= min(o, c) <= max(o, c) <= h:
            # Real PG and archived snapshots retain source-native counters.
            # Normalize before any reset detection, for both 1m and 5m.
            # Legacy caller-provided, untagged counters have their own basis.
            lots = snapshot_lots(c, row.get('volume'), row.get('amount'))
            if row.get('batch_id') or lots is not None:
                sample = dict(row, volume=lots)
                if (row.get('batch_id') or '').startswith('yz:'):
                    sample['source'] = 'market_snapshot_youzi'
                points[minute] = sample
            else:
                points[minute] = row

    return points


def bucket_trace(rows):
    """Display/evidence: distinct real minute observations decide completeness.

    Two source conventions coexist and are aligned separately, keeping both
    source_at and observed_at untouched:
    - snapshot samples (wb_market_minute, quality ok): source_at falls inside
      the start-labelled minute [minute, minute+1min);
    - published native 1m candles (quality calibrated): source_at equals the
      end label t, so the covered start minute is t-1min.
    Repeated snapshots of the same source minute never count as a new sample.
    Native 5m candles (native_evidence_id) are not minute observations.
    """
    points = []
    minutes = set()
    for row in rows:
        source = quote_time(row.get('source_at'))
        observed = quote_time(row.get('observed_at'))
        minute = quote_time(row.get('minute'))
        quality = row.get('quality')
        calibrated = quality == 'calibrated' or row.get('price_kind') == 'native_1m'
        if calibrated:
            # End-labelled native 1m: align to the covered start minute.
            end = quote_time(row.get('t')) or source
            covered = end - MINUTE if end is not None else None
            aligned = (covered is not None and source is not None
                       and (source == end or source.replace(second=0, microsecond=0) == covered)
                       and (minute is None or minute in (covered, end)))
            minute = covered
        else:
            if minute is None and source is not None:
                minute = source.replace(second=0, microsecond=0)
            aligned = (minute is not None and source is not None
                       and source.replace(second=0, microsecond=0) == minute)
        sampled = (quality in ('ok','calibrated') and minute is not None
                   and source is not None and observed is not None
                   and aligned and not row.get('native_evidence_id'))
        if sampled:
            minutes.add(minute)
        points.append({'source_at': source.isoformat() if source else None,
                       'observed_at': observed.isoformat() if observed else None,
                       'minute': minute.isoformat() if minute else None,
                       'sampled': sampled,
                       'source': row.get('source','market_snapshot_all')})
    stamps = sorted({quote_time(p['source_at']) for p in points if p['source_at']})
    span = (stamps[-1]-stamps[0]).total_seconds() if stamps else 0
    return {'points':points, 'sampled_minutes':len(minutes),
            'complete':len(minutes)>=4, 'span_seconds':span}


def aggregate(rows, day, now):
    """Completed snapshot candles. Counter bases and train/test cutoffs stay source-local."""
    day = date.fromisoformat(str(day))
    now = quote_time(now)
    if not now or day > now.date():
        return []
    points = _valid_points(rows,day,now)

    bars = []
    for begin, end in SESSIONS:
        start = datetime.combine(day, begin, SH)
        close = datetime.combine(day, end, SH)
        bucket = start
        while bucket + BUCKET <= min(close, now):
            times = [bucket + i * MINUTE for i in range(5)]
            samples = [(t, points[t]) for t in times if t in points]
            if samples:
                missing = [t.strftime('%H:%M') for t in times if t not in points]
                baseline = points.get(bucket - MINUTE)
                if bucket == start and baseline is None:
                    # A real closing counter on either side of the lunch break
                    # is usable. The morning auction can establish the opening baseline.
                    prior_start = time(9,25) if begin == time(9,30) else time(11,30)
                    prior_end = time(9,29) if begin == time(9,30) else time(11,30)
                    prior = [t for t in points if prior_start <= t.time() <= prior_end]
                    if prior:
                        baseline = points[max(prior)]
                v = _counter_delta('volume', baseline, samples, times[-1])
                amount = _counter_delta('amount', baseline, samples, times[-1])
                # Imported volume-only replay inputs have no spot turnover
                # contract. Apply the paired check to real tagged feeds.
                if baseline and baseline.get('batch_id'):
                    v = sampled_delta(0, v, amount)
                trace = bucket_trace([{**row,'minute':t} for t,row in samples])
                bars.append({
                    't': (bucket + BUCKET).strftime('%Y-%m-%d %H:%M:%S'),
                    'o': float(samples[0][1]['open']), 'h': max(float(r['high']) for _, r in samples),
                    'l': min(float(r['low']) for _, r in samples), 'c': float(samples[-1][1]['price']),
                    'v': v, 'amount': amount, 'volume_basis':'sampled_counter', 'quality': 'gappy' if len(samples) < 4 else 'ok',
                    'missing_minutes': missing, 'source': 'wb_market_minute',
                    'complete': trace['complete'], 'data_bucket': trace,
                    'source_at': quote_time(samples[-1][1]['source_at']).isoformat(),
                    'observed_at': max(quote_time(r['observed_at']) for r in
                                       ([baseline] if baseline is not None else [])+[r for _,r in samples]).isoformat(),
                })
            bucket += BUCKET
    return bars


class MinuteArchiveError(ValueError):
    """A published minute partition could not be used as trading evidence."""


def _archived_rows(codes, day, now):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from app.services.market_minute_archive import archive_path, archive_schema
    from app.datahub.parquet_query import minute_range

    grouped = defaultdict(list)
    try:
        with archive_path(day).open('rb') as stream:
            schema = pq.read_schema(stream)
            if not schema.equals(archive_schema(), check_metadata=True):
                raise MinuteArchiveError(f'{day} 分钟归档质量错误：数据集、版本或字段不符')
            stream.seek(0)
            at = quote_time(now)
            rows = minute_range(codes,day.isoformat(),day.isoformat(),layout='sample',opened=stream,asof=at)
            for row in rows:
                grouped[row['code']].append(row)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise MinuteArchiveError(f'{day} 分钟归档质量错误：无法读取文件') from exc
    except pa.ArrowException as exc:
        raise MinuteArchiveError(f'{day} 分钟归档质量错误：Parquet 内容无法解析') from exc
    return grouped


async def _raw_minutes_many(codes, day, now):
    """One indexed local query for an entire candidate round, with a common as-of."""
    codes = list(dict.fromkeys(codes))
    if not codes:
        return {}
    trade_day = date.fromisoformat(str(day))
    async with engine.connect() as conn:
        result = await conn.execute(text("""
            SELECT code, minute, open, high, low, price, volume, amount, source_at, observed_at, quality, batch_id
            FROM v_minute_ok
            WHERE trade_date=:day AND code=ANY(CAST(:codes AS varchar[]))
              AND minute<=:at AND source_at<=:at AND observed_at<=:at
            ORDER BY code, minute
        """), {'day': trade_day, 'codes': codes, 'at': quote_time(now)})
        grouped = defaultdict(list)
        for row in result.mappings():
            grouped[row['code']].append(row)
    # Archival moves a complete trading day atomically. Live-day reads always
    # terminate in SQL, even when a candidate has no observations yet.
    if not grouped and trade_day < datetime.now(SH).date():
        return await asyncio.to_thread(_archived_rows, codes, trade_day, now)
    return grouped


def one_minute_rows(rows, calibrated, day, now):
    """Source-minute samples have a start label; published 1m candles have an end label."""
    day,now=date.fromisoformat(str(day)),quote_time(now)
    points=_valid_points(rows,day,now)
    bars={}
    for begin,end in SESSIONS:
        base=datetime.combine(day,begin,SH)
        finish=min(now,datetime.combine(day,end,SH))
        while base+MINUTE<=finish:
            row=points.get(base)
            if row is not None:
                prior=points.get(base-MINUTE)
                if prior is None and base.time()==begin:
                    first,last=(time(9,25),time(9,29)) if begin==time(9,30) else (time(11,30),time(11,30))
                    anchor=max((t for t in points if first<=t.time()<=last),default=None)
                    prior=points.get(anchor)
                delta={}
                resets=[]
                for raw,key in (('volume','v'),('amount','amount')):
                    before=number(prior.get(raw)) if prior else None
                    after=number(row.get(raw))
                    delta[key]=None
                    if before is not None and after is not None and min(before,after)>=0:
                        if after<before:
                            resets.append(key)
                        delta[key]=max(0,after-before)
                if row.get('batch_id') or (prior and prior.get('batch_id')):
                    delta['v'] = None if resets else sampled_delta(0,delta['v'],delta['amount'])
                    if 'amount' in resets:
                        delta['amount'] = None
                t=base+MINUTE
                bars[t]={'t':t.strftime('%Y-%m-%d %H:%M:%S'),'o':float(row['open']),
                    'h':float(row['high']),'l':float(row['low']),'c':float(row['price']),**delta,
                    'quality':'ok','source':'wb_market_minute','price_kind':'sampled_quote_ohlc',
                    'sample_source':row.get('source','market_snapshot_all'),
                    'volume_basis':'sampled_counter','counter_resets':resets,
                    'source_at':quote_time(row['source_at']).isoformat(),
                    'observed_at':max(quote_time(x['observed_at']) for x in (row,prior) if x).isoformat()}
            base+=MINUTE
    for r in calibrated:
        t,seen=quote_time(r.get('t')),quote_time(r.get('observed_at'))
        if (not t or not seen or not t<=seen<=now or t.date()!=day or t.second or t.microsecond
                or not any(start<t.time()<=end for start,end in SESSIONS) or r.get('quality')!='calibrated'):
            continue
        o,h,l,c=(number(r.get(k)) for k in ('o','h','l','c'))
        if None in (o,h,l,c) or not 0<l<=min(o,c)<=max(o,c)<=h:
            continue
        bars[t]={**r,'t':t.strftime('%Y-%m-%d %H:%M:%S'),'o':o,'h':h,'l':l,'c':c,
                 'price_kind':'native_1m','volume_basis':'native_lots','counter_resets':[]}
    return [bars[t] for t in sorted(bars)]


def five_from_minutes(snapshot,one,day,now):
    """Real calibrated minute OHLC supplements sample candles. Never sum incompatible volumes."""
    by_end={b['t']:b for b in snapshot}
    # One-minute rows carry an end label; their sampled source minute is t-1.
    recent={quote_time(b['t'])-MINUTE:b for b in one}
    day=date.fromisoformat(str(day))
    for begin,end in SESSIONS:
        t=datetime.combine(day,begin,SH)+BUCKET
        close=min(quote_time(now),datetime.combine(day,end,SH))
        while t<=close:
            slots=[t-BUCKET+i*MINUTE for i in range(5)]
            rows=[recent[at] for at in slots if at in recent]
            calibrated=[b for b in rows if b['quality']=='calibrated']
            if calibrated:
                key=t.strftime('%Y-%m-%d %H:%M:%S')
                raw=by_end.get(key,{})
                gaps=[at.strftime('%H:%M') for at in slots if at not in recent]
                native=len(calibrated)==5 and all(number(b.get('v')) is not None for b in calibrated)
                v=sum(b['v'] for b in calibrated) if native else raw.get('v')
                amount=(sum(b['amount'] for b in calibrated)
                        if len(calibrated)==5 and all(number(b.get('amount')) is not None for b in calibrated)
                        else raw.get('amount'))
                trace = bucket_trace([{**recent[at],'minute':at} for at in slots if at in recent])
                by_end[key]=dict(t=key,o=rows[0]['o'],h=max(b['h'] for b in rows),
                    l=min(b['l'] for b in rows),c=rows[-1]['c'],v=v,amount=amount,
                    source='calibrated_1m' if len(calibrated)==5 else 'sampled_calibrated_1m',
                    quality='ok' if len(rows)>=4 else 'gappy',missing_minutes=gaps,
                    calibrated_minutes=len(calibrated),volume_basis='native_lots' if native else 'sampled_counter',
                    complete=trace['complete'],data_bucket=trace,
                    source_at=max(quote_time(b['source_at']) for b in rows).isoformat(),
                    observed_at=max(quote_time(b['observed_at']) for b in rows+([raw] if raw else [])).isoformat())
            t+=BUCKET
    return [by_end[t] for t in sorted(by_end)]


async def _minute_inputs(codes,day,now):
    from app.services.quote_calibrate import read_minutes
    codes=list(dict.fromkeys(codes))
    raw,calibrated=await asyncio.gather(_raw_minutes_many(codes,day,now), read_minutes(codes,day,now))
    one={c:one_minute_rows(raw.get(c,[]),calibrated.get(c,[]),day,now) for c in codes}
    return raw,one


async def bars1_many(codes,day,now):
    return (await _minute_inputs(codes,day,now))[1]


async def bars1(code,day,now):
    return (await bars1_many([code],day,now))[code]


async def minute_sets(codes,day,now):
    raw,one=await _minute_inputs(codes,day,now)
    five={c:five_from_minutes(aggregate(raw.get(c,[]),day,now),rows,day,now) for c,rows in one.items()}
    return one,five


async def bars5_many(codes,day,now):
    return (await minute_sets(codes,day,now))[1]


async def bars5(code, day, now):
    return (await bars5_many([code], day, now))[code]


# These evidence keys are written by native unadjusted kline_history (interval=5,
# cq=n). Do not use a chart cache's filesystem modification time as receipt time.
NATIVE_KEYS = ('paper_morning_minute','minute_5','intraday_5','paper_live_minute')



def native_bar(code, evidence, day, asof):
    api = evidence['api']
    prefix, _, suffix = api.partition(':')
    if prefix not in NATIVE_KEYS or suffix != code:
        return None
    raw = evidence['bar']
    if not isinstance(raw,dict):
        return None
    if raw.get('source_api','kline_history') not in ('kline_history','kline_latest'):
        return None
    for key in ('code','dm','full_code','symbol'):
        if raw.get(key) is not None and str(raw[key]).split('.')[0] != code:
            return None
    end = quote_time(raw.get('t'))
    received = quote_time(evidence['fetched_at'])
    if (not end or not received or end.date()!=day or received.date()!=day or not end<=received<=asof
            or end.minute%5 or end.second or end.microsecond
            or not any(start < end.time() <= close for start,close in SESSIONS)):
        return None
    if (number(raw.get('sf'))!=0 or raw.get('cq','n')!='n'
            or str(raw.get('interval','5')) not in ('5','5m')):
        return None
    o,h,l,c,v = (number(raw.get(k)) for k in ('o','h','l','c','v'))
    if any(x is None or x<=0 for x in (o,h,l,c,v)) or not l<=min(o,c)<=max(o,c)<=h:
        return None
    amount=number(raw.get('a'))
    lots_ok=verified_lots([{'a':amount,'v':v,'l':l,'h':h}])
    return dict(t=end.strftime('%Y-%m-%d %H:%M:%S'),o=o,h=h,l=l,c=c,v=v,
                amount=amount,native_lots_verified=lots_ok,quality='ok',source=api,source_at=end.isoformat(),
                observed_at=received.isoformat(),native_observed_at=received.isoformat(),
                native_evidence_id=evidence['evidence_id'])


async def execution_bars5_many(codes, day, now, *, snapshot=None):
    """Local execution inputs. Match verified native bars only to the same completed bucket."""
    codes=list(dict.fromkeys(codes))
    asof=quote_time(now)
    trade_day=date.fromisoformat(str(day))
    if not codes:
        return {}
    if snapshot is None:
        snapshot=await bars5_many(codes,trade_day,asof)
    expected = set()
    for begin,end in SESSIONS:
        bucket=datetime.combine(trade_day,begin,SH)+BUCKET
        while bucket<=min(asof,datetime.combine(trade_day,end,SH)):
            expected.add(bucket.strftime('%Y-%m-%d %H:%M:%S'))
            bucket+=BUCKET
    def needs_native(code):
        rows = [b for b in snapshot.get(code, []) if b['t'] in expected]
        if expected.difference(b['t'] for b in rows if b['quality']=='ok' and b['v'] is not None):
            return True
        # A numeric counter from a sampled minute cannot be compared with
        # native lots. Attach any already-received same-bucket native volume
        # without replacing complete price bars or converting raw counters.
        bases = {b.get('volume_basis') for b in rows}
        return {'native_lots', 'sampled_counter'} <= bases

    need=[code for code in codes if needs_native(code)]
    if not need:
        return {code:merge_execution_bars(snapshot.get(code,[]),{}) for code in codes}
    # One indexed batch lookup. DISTINCT ON keeps the last observation of each
    # bucket before the as-of, including a correction or a newly invalid candle.
    apis=[prefix+':'+code for code in need for prefix in NATIVE_KEYS]
    async with engine.connect() as conn:
        result=await conn.execute(text("""
            WITH receipts AS (
                SELECT e.api,e.fetched_at,e.id AS evidence_id,b.bar->>'t' AS stamp,
                       CASE WHEN count(DISTINCT b.bar)=1 THEN (array_agg(b.bar))[1] END AS bar
                FROM wb_evidence_history e CROSS JOIN LATERAL jsonb_array_elements(
                  CASE WHEN jsonb_typeof(e.payload)='array' THEN e.payload ELSE '[]'::jsonb END
                ) AS b(bar)
                WHERE e.trade_date=:day AND e.api=ANY(CAST(:apis AS text[])) AND e.status='ready'
                  AND e.fetched_at BETWEEN :start AND :at
                GROUP BY e.id,e.api,e.fetched_at,b.bar->>'t'
            )
            SELECT DISTINCT ON (api,stamp) api,fetched_at,evidence_id,bar FROM receipts
            ORDER BY api,stamp,fetched_at DESC,evidence_id DESC
        """),{'day':trade_day.isoformat(),'start':datetime.combine(trade_day,time.min,SH),
              'at':min(asof,datetime.combine(trade_day,time.max,SH)), 'apis':apis})
        versions=defaultdict(list)
        for record in result.mappings():
            code=record['api'].partition(':')[2]
            bar=native_bar(code,record,trade_day,asof)
            if bar is not None:
                versions[code,bar['t']].append(bar)
    native=defaultdict(dict)
    for (code,stamp),bars in versions.items():
        # Independent local aliases of the same vendor candle must agree.
        if len({tuple(b[key] for key in ('o','h','l','c','v')) for b in bars})==1:
            native[code][stamp]=max(bars,key=lambda b:(b['observed_at'],b['native_evidence_id']))
    return {code:merge_execution_bars(snapshot.get(code,[]),native[code]) for code in codes}


def merge_execution_bars(samples, native):
    local={row['t']:row for row in samples}
    selected=[]
    for end in sorted(local.keys() | native.keys()):
        sampled,official=local.get(end),native.get(end)
        if sampled is None:
            stamp=quote_time(end)
            # Label T is the exclusive right edge of [T-5,T): start minutes T-5..T-1.
            missing=[(stamp-n*MINUTE).strftime('%H:%M') for n in range(5,0,-1)]
            quality='missing'
        else:
            missing=sampled['missing_minutes']
            quality=sampled['quality']
        if official and (sampled is None or sampled['quality']!='ok' or sampled['v'] is None):
            row={**official,'missing_minutes':missing}
        else:
            row=dict(sampled)
        if sampled and sampled.get('data_bucket'):
            row['data_bucket']=sampled['data_bucket']
            row['complete']=sampled['data_bucket']['complete']
        row.update(execution_local=True,snapshot_quality=quality,snapshot_missing_minutes=missing,
                   snapshot_volume_missing=sampled is None or sampled['v'] is None)
        if official:
            row.update(native_volume=official['v'] if official['native_lots_verified'] else None,
                       native_lots_verified=official['native_lots_verified'],native_observed_at=official['native_observed_at'],
                       native_volume_source=official['source'],native_evidence_id=official['native_evidence_id'])
        selected.append(row)
    return selected
