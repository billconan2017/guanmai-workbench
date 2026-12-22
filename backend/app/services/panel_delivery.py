"""Bounded event-driven panel collection and explicit long-tail queries.

Keys contain normalized business arguments only. Store successful public data
only, never credentials, private state, exception bodies or failed responses.
"""
import asyncio
from datetime import datetime
import hashlib
import json
from time import monotonic
from app.services import derive
from app.services.data_evidence import SH, quote_time

_tasks={}
_cooling={}
_slots=asyncio.Semaphore(2)
ON_DEMAND={'sector-kline','stock-kline','minute','auction-curve','data-query'}


def _key(kind,args):
    key=hashlib.sha256(json.dumps(args,sort_keys=True,default=str).encode()).hexdigest()
    return derive.DERIVED/'receipts'/kind/(key+'.json')


def _read(path):
    try:
        hit=json.loads(path.read_text())
        return hit if isinstance(hit,dict) and hit.get('received_at') else None
    except (OSError,ValueError):
        return None


def cached_sector(code,period,days,adjust='0'):
    return _read(_key('sector-kline',[code,str(period),int(days),str(adjust)]))


def _time(payload, received):
    rows=payload.get('rows') or payload.get('points') or []
    last=rows[-1] if isinstance(rows,list) and rows and isinstance(rows[-1],dict) else {}
    return payload.get('as_of') or payload.get('uptime') or last.get('t') or last.get('at') or payload.get('fetched_at') or received


def _finished(path):
    _tasks.pop(path,None)
    for key,until in list(_cooling.items()):
        if until<monotonic():
            _cooling.pop(key,None)


async def _fetch(path, kind, call):
    try:
        async with _slots, asyncio.timeout(48):
            body=await call()
        if not body or body.get('ok') is False or body.get('status') in ('missing','error','warming'):
            return None
        if 'rows' in body and not body['rows']:
            return None
        stamp=datetime.now(SH).isoformat()
        result={**body,'received_at':stamp,'as_of':_time(body,stamp),
                'src_chain':[body.get('source_api') or body.get('source') or kind,'local_receipt']}
        await asyncio.to_thread(derive._write_json,path,result)
        _cooling.pop(path,None)
        return result
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning('panel %s collection failed: %s',kind,type(exc).__name__)
        return None
    finally:
        if not asyncio.current_task().cancelling() and path in _cooling:
            _cooling[path]=monotonic()+30


async def deliver(kind,args,call,*,ttl=30,wait=False,force=False):
    if wait and kind not in ON_DEMAND:
        raise ValueError('不允许同步回源')
    path=_key(kind,args)
    old=await asyncio.to_thread(_read,path)
    stamp=quote_time(old.get('received_at')) if old else None
    if not force and stamp and 0<=(datetime.now(SH)-stamp).total_seconds()<ttl:
        return {**old,'fetched_live':False}
    task=_tasks.get(path)
    if task is None and _cooling.get(path,0)<=monotonic() and len(_tasks)<32:
        _cooling[path]=monotonic()+60
        task=_tasks[path]=asyncio.create_task(_fetch(path,kind,call),name='panel-'+kind)
        task.add_done_callback(lambda _: _finished(path))
    if wait and not old and task:
        try:
            body=await asyncio.wait_for(asyncio.shield(task),timeout=6)
            if body:
                return {**body,'fetched_live':True}
        except TimeoutError:
            pass
    if old:
        return {**old,'stale':True,'fetched_live':False,'refreshing':bool(task),
                'reason':'沿用上次本地收件，正在更新' if task else '上次收件已过期'}
    return dict(ok=False,status='warming' if task else 'missing',retry_after=2 if task else 30,
                rows=[],points=[],as_of=None,src_chain=[],fetched_live=False,
                reason='正在补齐本地收件' if task else '本地暂无可用收件，稍后重试')


async def sector(code,period,days,adjust='0'):
    from app.youzi import service
    key=[code,str(period),int(days),str(adjust)]
    return await deliver('sector-kline',key,lambda:service.sector_kline(*key),
                         ttl=3600 if period=='1d' else 60,wait=True)



def schedule(kind,args,call,*,ttl=60):
    """Deduplicated collection for services that already own their durable store."""
    path=_key(kind,args)
    if path in _tasks or _cooling.get(path,0)>monotonic() or len(_tasks)>=32:
        return False
    async def run():
        try:
            async with _slots, asyncio.timeout(50):
                await call()
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('collect %s: %s',kind,type(exc).__name__)
    _cooling[path]=monotonic()+ttl
    task=_tasks[path]=asyncio.create_task(run(),name='collect-'+kind)
    task.add_done_callback(lambda _: _finished(path))
    return True
