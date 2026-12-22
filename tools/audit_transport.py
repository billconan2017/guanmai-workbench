"""Coalesce repeated browser reads during exploration; every stored body originates on the audited service."""
import asyncio
from collections import Counter
from urllib.parse import urlsplit


class AuditTransport:
    def __init__(self,client):
        self.client=client
        self.payloads={}
        self.inflight={}
        self.read_slot=asyncio.Semaphore(1)
        self.stats=Counter()

    async def handle(self,route):
        req=route.request;path=urlsplit(req.url).path
        if req.method not in {'GET','HEAD','OPTIONS'}:
            if req.method=='POST' and path.endswith('/workbench/data-query'):
                try:
                    if req.post_data_json.get('refresh') is False:return await route.continue_()
                except (ValueError,AttributeError):pass
            self.stats['blocked_writes']+=1
            return await route.abort('blockedbyclient')
        if req.method!='GET' or '/stream' in path:return await route.continue_()
        # Opening hundreds of panes repeatedly must not recompute full-market snapshots on the service.
        # Replay only successful, complete local GET responses in this single audit. No synthetic records.
        key=req.url
        if key in self.payloads:
            self.stats['browser_cache_hits']+=1
            return await route.fulfill(**self.payloads[key])
        task=self.inflight.get(key)
        if task is None:
            task=asyncio.create_task(self.fetch(key));self.inflight[key]=task
        else:self.stats['joined_reads']+=1
        try:
            result=await asyncio.shield(task)
            if result['status']==200:self.payloads[key]=result
            return await route.fulfill(**result)
        except Exception:
            self.stats['read_errors']+=1
            try:return await route.abort()
            except Exception:return
        finally:
            if task.done() and self.inflight.get(key) is task:self.inflight.pop(key,None)

    async def fetch(self,url):
        async with self.read_slot:
            self.stats['service_reads']+=1
            response=await self.client.get(url,timeout=30000)
            try:
                return {'status':response.status,'content_type':response.headers.get('content-type','application/json'),
                        'body':await response.body()}
            finally:await response.dispose()


class PageReads:
    def __init__(self,page):
        self.pending=set()
        page.on('request',self.start)
        page.on('requestfinished',lambda r:self.pending.discard(r))
        page.on('requestfailed',lambda r:self.pending.discard(r))

    def start(self,r):
        if r.resource_type in ('xhr','fetch') and '/stream' not in r.url:self.pending.add(r)

    async def settle(self,seconds=15):
        loop=asyncio.get_running_loop();until=loop.time()+seconds
        while True:
            await asyncio.sleep(.1)
            if not self.pending or loop.time()>=until:return not self.pending
