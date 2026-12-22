"""Local display archives. Never used for signals or order execution."""
import asyncio
from datetime import datetime, timedelta
from functools import lru_cache
import hashlib
import json
import logging
from time import monotonic

from fastapi import Response
from pydantic_core import to_json
from app.services import derive
from app.services.data_evidence import SH

log=logging.getLogger(__name__)
_builds={}
_cooldown={}
_permit=asyncio.Semaphore(1)
_PRICE=('t','o','h','l','c','v')


def encode(body,field='items',fmt='compact',names=_PRICE):
    """Keep each chart's amount, source and verification flags out of its price vector."""
    if fmt=='obj' or not body.get(field):
        return body
    rows=body[field]
    extra=sorted({key for b in rows for key in b if key not in names})
    return {**body,'columns':names,'extra_columns':extra,
            field:[[b.get(k) for k in names] for b in rows],
            'extras':[[b.get(k) for k in extra] for b in rows]}


def response(request,body,*,immutable=False):
    payload=to_json(body)
    headers={'Cache-Control':'no-store','X-Data-Gaps':str((body.get('gaps') or {}).get('count',0))}
    if immutable and body.get('status') not in ('missing','warming'):
        # Include the representation: compact and obj must not share a validator.
        etag='"'+hashlib.sha256(payload).hexdigest()+'"'
        headers.update({'Cache-Control':'public, max-age=86400, immutable','ETag':etag})
        if request.headers.get('if-none-match')==etag:
            return Response(status_code=304,headers=headers)
    return Response(payload,media_type='application/json',headers=headers)


def read_doc(kind,day):
    if kind=='classify':
        from app.services.classify import load_day
        doc=load_day(day)
    else:
        doc=derive.read_json(kind,day)
    if not doc or doc.get('day')!=day:
        return dict(day=day,status='missing',as_of=None,src_chain=[],reason='该交易日暂无本地归档')
    status='ready'
    if kind=='breadth' and not doc.get('pool_total'):
        status='missing'
    if kind=='market_snapshot' and (doc.get('degraded') or not doc.get('review_eligible')):
        status='partial'
    return {'as_of':None,'src_chain':['derived/'+kind],'status':status,
            **({'reason':'未取得当日有效快照'} if status=='missing' else {}),**doc}


@lru_cache(maxsize=2)
def _index(path,mtime_ns,size):
    return json.loads(path.read_text())['days']


def _read(code, day, period, sessions):
    p=derive.DERIVED/'manifest.json'
    try:
        stat=p.stat()
        manifest=_index(p,stat.st_mtime_ns,stat.st_size)
    except (OSError,ValueError,KeyError):
        manifest={}
    if period not in manifest.get(day,{}) or not (derive.DERIVED/'kline'/period/f'date={day}'/'part.parquet').exists():
        return None
    days=sorted(d for d in manifest if d<=day and period in manifest[d])[-sessions:]
    interval=derive.INTERVAL.get(period)
    rows,missing,partial,versions=[],[],[],[]
    for d in days:
        records=derive.read_bars(d,period,code)
        versions.append(manifest[d][period]['source_fingerprint'])
        if not records:
            missing.append(d)
            continue
        seen=set()
        for r in records:
            close=(datetime.fromisoformat(r['ts'])+timedelta(minutes=interval)).isoformat(' ') if interval else d
            seen.add(close)
            if r['partial']:
                partial.append(close)
            rows.append(dict(t=close,o=r['open'],h=r['high'],l=r['low'],c=r['close'],v=None if r.get('volume_incomplete') else r['volume'],
                a=None if r.get('amount_incomplete') else r['amount'],
                incomplete_totals=bool(r.get('volume_incomplete') or r.get('amount_incomplete')),src=r['src'],source=r['src'],complete=not r['partial'],
                degraded=r['degraded'],ts=r['ts'],adjust=r['adjust'],volume_basis='native_lots'))
        if interval:
            for h,m in ((9,30),(13,0)):
                base=datetime.fromisoformat(d).replace(hour=h,minute=m)
                partial.extend(t for i in range(interval,121,interval)
                    if (t:=(base+timedelta(minutes=i)).isoformat(' ')) not in seen)
    gaps=dict(missing_days=missing,missing_times=sorted(partial),count=len(missing)+len(partial))
    stamp=rows[-1]['t'] if rows else None
    return dict(code=code,day=day,period=period,trade_days=days,interval=interval,
                status=('partial' if gaps['count'] else 'ready') if rows else 'missing',
                **({'reason':'本地该股暂无该周期数据'} if not rows else {}),
                gaps=gaps,missing_times=gaps['missing_times'],items=rows,through_day=stamp[:10] if stamp else None,
                adjustment=rows[-1]['adjust'] if rows else None,as_of=stamp,
                src_chain=['derived/kline',*sorted(set(r['src'] for r in rows))],
                source_fingerprint=versions[0] if len(versions)==1 else hashlib.sha256('|'.join(versions).encode()).hexdigest(),
                cache=dict(hit=True,source='local',stale=False,bars=len(rows)),
                degraded=any(r['degraded'] for r in rows))


def _enqueue(day):
    if day in _builds or _cooldown.get(day,0)>monotonic() or not derive._partition(day).is_dir():
        return day in _builds
    async def run():
        try:
            async with _permit:
                await asyncio.to_thread(derive.rebuild_day,day)
        except Exception:
            _cooldown[day]=monotonic()+300
            log.exception('local derive failed for %s',day)
        finally:
            _builds.pop(day,None)
    _builds[day]=asyncio.create_task(run(),name='derive-'+day)
    return True


async def kline(code, day, period, sessions=1):
    if day==datetime.now(SH).date().isoformat():
        from app.services import session_hot
        bars=await session_hot.local_bars(day,code,period) if period in derive.INTERVAL else []
        bars=bars or []
        rows=[dict(t=b['time'],o=b['open'],h=b['high'],l=b['low'],c=b['close'],
                   v=b.get('volume_lots'),a=b.get('amount_yuan'),src=b.get('source'),
                   complete=b.get('complete',False)) for b in bars]
        if rows:
            return dict(day=day,code=code,items=rows,as_of=bars[-1].get('source_at') or rows[-1]['t'],status='partial' if not rows[-1]['complete'] else 'ready',
                        adjustment='n',period=period,src_chain=['session_hot'])
        return dict(day=day,code=code,items=[],status='missing',as_of=None,src_chain=[],
                    reason='当日热层未就绪，查看本地行情')
    body=await asyncio.to_thread(_read,code,day,period,sessions)
    if period=='1d' and (not body or day in body['gaps']['missing_days']):
        # A suspended/missing series row can also be in a verified local
        # revision. Accept exactly the requested date and adjustment, never
        # the previous close or a different day from the provider cache.
        from app.chart_feed.period_cache import resolve_period
        fallback=await resolve_period(code,day,'day','f',view='asof',local_only=True)
        last=next((b for b in reversed(fallback.get('items') or []) if b['t']==day),None)
        if last and fallback.get('adjustment') in ('f','前复权'):
            row={**last,'ts':day+' 15:00:00','src':last.get('source','local_daily'),
                 'complete':True,'adjust':'f'}
            if not body:
                if sessions!=1:
                    _enqueue(day)
                body=dict(day=day,code=code,period=period,items=[],
                          gaps=dict(missing_days=[],missing_times=[],count=0),src_chain=[])
            gaps=body['gaps']
            gaps['missing_days']=[d for d in gaps['missing_days'] if d!=day]
            gaps['count']=len(gaps['missing_days'])+len(gaps['missing_times'])
            body.pop('reason',None)
            body['items'].append(row)
            body.update(adjustment='f',as_of=day,through_day=day,
                        status='partial' if gaps['count'] else 'ready',
                        src_chain=list(dict.fromkeys([*(body['src_chain'] if len(body['items'])>1 else []),
                                                      'local_daily',row['src']])),
                        cache=dict(hit=True,source='local',bars=len(body['items'])),local_revision=True)
    if body is not None:
        return body
    warming=_enqueue(day)
    return dict(code=code,day=day,items=[],status='warming' if warming else 'missing',
                as_of=None,src_chain=[],retry_after=2 if warming else None,
                reason='本地分区构建中' if warming else '该日没有可用的本地分区')


async def terminal(code,day,period,view,sessions):
    """Open the archive without shortening older multi-year or native hourly history."""
    from app.chart_feed.period_cache import resolve_period
    today=day==datetime.now(SH).date().isoformat()
    base=await kline(code,day,period,sessions)
    if period not in ('1d','60m') and base.get('items') and not today:
        return base
    if period in ('15m','30m'):
        return base  # client falls back to the existing local 5m projection
    if period in ('5m','15m') and today and base.get('items') and sessions==1:
        return base
    alias={'1d':'day','60m':'1h'}.get(period,period)
    old=await resolve_period(code,day,alias,'f' if alias=='day' else 'n',view=view,local_only=True)
    prior=old.get('items') or []
    if not prior:
        return base if base.get('items') else old
    # Accept a derived row only at an identical basis and date. Never splice
    # current forward-adjusted OHLC into a different historical price series.
    by_stamp={b['t']:b for b in base.get('items',[]) if b['complete']}
    used=0
    items=[]
    for row in prior:
        other=by_stamp.get(row['t'])
        if other and (period!='1d' or other['adjust']=='f') and all(
            row.get(k)==other.get(k) for k in ('o','h','l','c','v')):
            used+=1
            row={**row,**other}
        items.append(row)
    return {**old,'items':items,'as_of':items[-1]['t'],'derived_matches':used,
            'src_chain':['local_history',*base['src_chain']] if used else ['local_history']}
