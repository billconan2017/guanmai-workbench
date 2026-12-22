"""Real full-market receipts, source watermarks and retrospective sampling diagnostics."""
import asyncio
from collections import OrderedDict
from datetime import date, datetime, timedelta
from statistics import mean

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number
from app.liangmai.snapshot_circuit import in_source_session, market_sample
from app.services.data_evidence import quote_time, SH

API = 'market_snapshot_all'
MIN_CODES = 1000  # Exactly the collector's existing market_stamp quorum.
_raw_cache = OrderedDict()


def packet_samples(payload, observed, with_points=False):
    sample=market_sample(payload,observed,with_points=with_points)
    return sample.watermark,sample.valid_codes,sample.points


async def record_receipt(conn, evidence_id, day, result, observed):
    """Record once per actual transport. Replays and cache hits cannot manufacture a poll."""
    meta=result.get('_meta',{})
    if not meta.get('providerAttemptedAt') and (number(meta.get('remoteCalls')) or 0)<=0:
        return None
    observed=(quote_time(meta.get('fetchedAt')) or observed).astimezone(SH)
    attempted=quote_time(meta.get('providerAttemptedAt'))
    raw=result.get('_snapshot_audit',result.get('data'))
    if observed.date().isoformat()!=day:
        return None
    stamp=quote_time(meta.get('sampleWatermark')) or quote_time(meta.get('sampleOutsideAt'))
    if meta.get('sampleCodes') is not None and stamp is not None:
        count=meta['sampleCodes']
    else:
        stamp,count,_=await asyncio.to_thread(packet_samples,raw,observed)
    previous=await conn.scalar(text("""SELECT max(source_at) FROM wb_feed_receipt
          WHERE trade_date=CAST(:day AS date) AND quality='ok' AND observed_at<=:at"""),
          dict(day=date.fromisoformat(day),at=observed))
    same=stamp is not None and previous is not None and stamp==previous
    qualified=stamp is not None and 0<=(observed-stamp).total_seconds()<=120
    if same:quality='repeat'
    elif not result.get('ok'):
        quality='unqualified' if result.get('_snapshot_audit') and result.get('code') in (
            'source_outside_session','source_insufficient','source_stale','source_regressed','closed_session_tape') else 'failed'
    elif not qualified or (previous and stamp<previous):quality='unqualified'
    else:quality='ok'
    inserted=await conn.scalar(text("""INSERT INTO wb_feed_receipt
       (evidence_id,trade_date,observed_at,attempted_at,source_at,qualified_codes,quality,error_code,repeat_count)
       VALUES(:id,CAST(:day AS date),:at,:attempted,:stamp,:count,:quality,:error,:repeat_n)
       ON CONFLICT DO NOTHING RETURNING evidence_id"""),
       dict(id=evidence_id,day=date.fromisoformat(day),at=observed,attempted=attempted,stamp=stamp,count=count,quality=quality,repeat_n=None if raw else 0,
            error=None if result.get('ok') else str(result.get('code'))[:48]))
    if inserted is None:
        return await conn.scalar(text('SELECT evidence_id FROM wb_feed_receipt WHERE evidence_id=:id OR attempted_at=:attempted LIMIT 1'),
                                 dict(id=evidence_id,attempted=attempted))
    return evidence_id


async def write_points(conn,evidence_id,day,points):
    import json
    # The compact index records distinct source instants even if they fall in the
    # same minute. Looking up only the latest minute row would miss A->B->A repeats.
    packed=json.dumps([dict(code=c,at=t.isoformat(),valid=v) for (c,t),v in points.items()],separators=(',',':'))
    await conn.execute(text("""WITH written AS (
        INSERT INTO wb_feed_observation(evidence_id,code,source_at,minute,quality)
        SELECT :id,p.code,p.at,date_trunc('minute',p.at),
            CASE WHEN NOT p.valid THEN 'invalid'
                 WHEN EXISTS (SELECT 1 FROM wb_feed_observation o WHERE o.code=p.code AND o.source_at=p.at
                         AND o.quality IN ('ok','repeat'))
                 OR EXISTS (SELECT 1 FROM wb_market_minute m WHERE m.trade_date=CAST(:day AS date)
                    AND m.code=p.code AND m.minute=date_trunc('minute',p.at) AND m.quality='ok'
                    AND (m.source_at=p.at OR m.first_source_at=p.at))
            THEN 'repeat' ELSE 'ok' END
        FROM jsonb_to_recordset(CAST(:points AS jsonb)) AS p(code text,at timestamptz,valid boolean)
        ON CONFLICT DO NOTHING RETURNING quality)
        UPDATE wb_feed_receipt SET repeat_count=(SELECT count(*) FROM written WHERE quality='repeat'),
          quality=CASE WHEN source_at IS NOT NULL AND EXISTS(SELECT 1 FROM written WHERE quality='repeat')
                       AND NOT EXISTS(SELECT 1 FROM written WHERE quality='ok')
                       THEN 'repeat' ELSE quality END
        WHERE evidence_id=:id"""),dict(id=evidence_id,day=day,points=packed))


def window(day=None,start=None,end=None,now=None):
    from datetime import date,time
    now=(now or datetime.now(SH)).astimezone(SH)
    day=date.fromisoformat(day) if isinstance(day,str) else day or now.date()
    if day>now.date():
        raise ValueError('不能查询未来交易日')
    def bound(value):
        if value is None:return None
        if isinstance(value,str):value=time.fromisoformat(value)
        if value.tzinfo is not None:raise ValueError('请使用上海本地时分')
        return datetime.combine(day,value,SH)
    finish=bound(end) or (now if day==now.date() else datetime.combine(day,time(15),SH))
    finish=min(finish,now)
    begin=bound(start) or max(finish-timedelta(minutes=60),datetime.combine(day,time(),SH))
    if begin>=finish:raise ValueError('起始时间须早于结束时间')
    return day,begin,finish


async def load_receipts(day,begin,end):
    """Historical inputs come only from the original evidence IDs and their unmodified payloads."""
    async with engine.connect() as conn:
        has_receipts=await conn.scalar(text("SELECT to_regclass('wb_feed_receipt') IS NOT NULL"))
        join="LEFT JOIN wb_feed_receipt r ON r.evidence_id=e.id" if has_receipts else ""
        fields="r.source_at,r.qualified_codes,r.quality,r.error_code AS receipt_error,r.repeat_count,r.observed_at" if has_receipts else (
            'NULL::timestamptz AS source_at,NULL::int AS qualified_codes,NULL::text AS quality,'
            'NULL::text AS receipt_error,NULL::int AS repeat_count,NULL::timestamptz AS observed_at')
        timestamp='coalesce(r.observed_at,e.fetched_at)' if has_receipts else 'e.fetched_at'
        args=dict(day=day.isoformat(),start=begin,end=end)
        rows=(await conn.execute(text(f"""WITH ids AS (
            SELECT e.id FROM wb_evidence_history e {join} WHERE e.api='market_snapshot_all' AND e.trade_date=:day
             AND {timestamp} BETWEEN :start AND :end
            UNION ALL (SELECT e.id FROM wb_evidence_history e {join} WHERE e.api='market_snapshot_all' AND e.trade_date=:day
             AND e.status='ready' AND {timestamp}<:start ORDER BY {timestamp} DESC,e.id DESC LIMIT 1))
            SELECT e.id,e.status,e.fetched_at,
            CASE WHEN e.status='error' THEN e.payload->>'error_code' END AS legacy_error,
            CASE WHEN e.status='error' THEN e.payload->>'remote_calls' END AS remote_calls,{fields}
            FROM ids JOIN wb_evidence_history e ON e.id=ids.id {join} ORDER BY e.fetched_at,e.id"""),args)).mappings().all()
        results=[dict(row) for row in rows]
        missing={}
        for row in results:
            row['at']=(row.get('observed_at') or row['fetched_at']).astimezone(SH)
            row['origin']='receipt' if row['quality'] else 'historical_raw'
            row['error_code']=row['receipt_error'] or row['legacy_error']
            stamp=row.get('source_at')
            if stamp and not in_source_session(stamp.astimezone(SH)):
                # Earlier circuit versions accepted recess timestamps. Keep the
                # immutable receipt and recheck its original securities for this read.
                row['original_header']=dict(source_at=stamp.astimezone(SH).isoformat(),quality=row['quality'],
                                            qualified_codes=row['qualified_codes'])
                row['quality']=None
                row['reason']='source_outside_session'
            if row.get('original_header') or (row['origin']=='historical_raw' and row['status']=='ready'):
                key=(row['id'],row['fetched_at'])
                if key in _raw_cache:
                    row['source_at'],row['qualified_codes']=_raw_cache[key]
                else:
                    missing[row['id']]=row
        if missing:
            # Bound peak memory to one source packet. Future polls query the small
            # receipt table; old packets get a bounded process-local summary.
            stream=await conn.stream(text("""SELECT id,payload FROM wb_evidence_history WHERE id=ANY(:ids)
                       ORDER BY id""").execution_options(yield_per=1),dict(ids=list(missing)))
            async for key,payload in stream:
                row=missing[key]
                if row['status']=='error':
                    payload=payload.get('source_packet') if isinstance(payload,dict) else None
                mark,count,_=await asyncio.to_thread(packet_samples,payload,row['at'])
                row['source_at'],row['qualified_codes']=mark,count
                _raw_cache[key,row['fetched_at']]=mark,count
                if len(_raw_cache)>512:_raw_cache.popitem(last=False)
        return results


def summarize(day,begin,end,rows):
    def counts():return dict(updates=0,repeat=0,failed=0,unqualified=0,local_skips=0,
                             received=0,logged_repeats=0,verified_transport_failures=0,unknown_transport_failures=0)
    bins={}
    t=begin.replace(minute=begin.minute//10*10,second=0,microsecond=0)
    while t<=end:
        bins[t]=dict(start=t.isoformat(),end=min(end,t+timedelta(minutes=10)).isoformat(),**counts())
        t+=timedelta(minutes=10)
    previous=None
    updates=[]
    successes=[]
    received=[]
    ordered=[]
    total=counts()
    for r in sorted(rows,key=lambda v:(v['at'],v['id'])):
        at=r['at'].astimezone(SH)
        if at>end:continue
        mark=r.get('source_at');mark=mark.astimezone(SH) if mark else None
        qualified=mark and in_source_session(mark) and 0<=(at-mark).total_seconds()<=120 and (r.get('qualified_codes') or 0)>=MIN_CODES
        repeated=r.get('quality')=='repeat' or (mark is not None and mark==previous)
        if r['status']=='local' or (r.get('remote_calls') is not None and number(r['remote_calls'])==0 and r['status']=='error'):
            kind='local_skips'
        elif repeated:kind='repeat'
        elif r.get('quality')=='unqualified' or (r.get('original_header') and not qualified):kind='unqualified'
        elif r['status']=='error' or r.get('quality')=='failed':kind='failed'
        elif r['status']=='ready' and qualified and (not previous or mark>previous):kind='updates'
        else:kind='unqualified'
        if kind=='updates' or (kind=='repeat' and previous is None and qualified):previous=mark
        if at<begin:continue
        bucket=bins[at.replace(minute=at.minute//10*10,second=0,microsecond=0)]
        for obj in (bucket,total):
            obj[kind]+=1
            if kind!='local_skips':obj['received']+=1
            obj['logged_repeats']+=r.get('repeat_count') or 0
            if kind=='failed':
                obj['verified_transport_failures' if r.get('origin')=='receipt' or (number(r.get('remote_calls')) or 0)>0
                    else 'unknown_transport_failures']+=1
        if kind!='local_skips':received.append(at)
        if kind in ('updates','repeat'):successes.append(at)
        if kind=='updates':updates.append(mark)
        ordered.append(dict(id=r['id'],observed_at=at.isoformat(),source_at=mark.isoformat() if mark else None,
                            kind=kind,origin=r['origin'],qualified_codes=r.get('qualified_codes'),
                            error_code=r.get('error_code'),repeat_rows=r.get('repeat_count'),
                            reason=r.get('reason') or r.get('error_code'),
                            original_header=r.get('original_header')))
    def gaps(stamps):
        # Lunch is not a provider update interval.
        return [(b-a).total_seconds() for a,b in zip(stamps,stamps[1:]) if (a.hour<12)==(b.hour<12)]
    def avg(series):return round(mean(series),2) if series else None
    intervals,arrivals=gaps(updates),gaps(received)
    nearby=sum(110<=v<=130 for v in intervals)
    healthy_polls=gaps(successes)
    # Double-side evidence: adjacent distinct reliable source watermarks AND
    # intervening successful reads of the same watermark at a finer cadence.
    confirmed=(len(intervals)>=10 and nearby/len(intervals)>=.9 and total['repeat']>=5
               and healthy_polls and sum(dt<=75 for dt in healthy_polls)>=.8*len(healthy_polls)
               and total['failed']<=.1*max(1,total['received']))
    return dict(day=day.isoformat(),start=begin.isoformat(),end=end.isoformat(),source='market_snapshot_all',
        source_updates=total['updates'],average_interval_seconds=avg(intervals),max_interval_seconds=max(intervals,default=None),
        repeated_batches=total['repeat'],failed_batches=total['failed'],observation_average_seconds=avg(arrivals),
        observation_max_seconds=max(arrivals,default=None),**{k:v for k,v in total.items() if k not in ('updates','repeat','failed')},
        bins=[r for r in bins.values() if r['start']!=end.isoformat() or r['received'] or r['local_skips']],
        granularity=dict(confirmed=bool(confirmed),seconds=120 if confirmed else None,
            label='实测源水位约每2分钟更新' if confirmed else '尚未确认上游更新粒度',
            intervals=len(intervals),near_120s=nearby,successful_intervals=len(healthy_polls),
            observed_under_75s=sum(dt<=75 for dt in healthy_polls)),
        last_source_at=previous.isoformat() if previous else None,
        definition='按每批第1000个有效证券的最新源时间去重，统计窗口首个新水位与其后推进。间隔按源时间，排除午休；失败与重复按实收时间分桶。',
        details=ordered)


async def report(day=None,start=None,end=None,*,now=None):
    day,begin,finish=window(day,start,end,now)
    return summarize(day,begin,finish,await load_receipts(day,begin,finish))
