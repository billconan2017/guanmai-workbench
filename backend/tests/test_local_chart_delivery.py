import asyncio
import json
from types import SimpleNamespace

from app.chart_feed.reader import LocalSnapshots,stream_event,sse_packet


def test_concurrent_reads_reuse_one_disk_read_and_sse_keeps_revisions():
    async def run():
        class Store:
            revision=1
            reads=0
            def intraday_version(self,code,day):return (self.revision,)
            def read_intraday(self,code,day):
                self.reads+=1
                rows=[{'time':day+' 09:30:00','close':7+self.revision}]
                if self.revision==2:rows.append({'time':day+' 09:31:00','close':10})
                return SimpleNamespace(rows=rows,quality={},frequency='1m')
        state='fresh'
        checked_at='10:00'
        async def status(code,day):
            return dict(status=state,checked_at=checked_at,source_time=None)
        store=Store()
        local=LocalSnapshots(store,status,probe_seconds=0)
        key=('600198','2026-12-08')
        results=await asyncio.gather(*(local.read(*key) for _ in range(25)))
        original=results[0]
        assert store.reads==1 and len({s['version'] for s in results})==1
        checked_at='10:01'
        rechecked=await local.read(*key)
        assert rechecked['collection']['checked_at']==checked_at and stream_event(original,rechecked) is None
        store.revision=2
        second=await local.read(*key)
        assert local.previous(*key, original['version'])==rechecked
        kind,patch=stream_event(original,second)
        assert kind=='bars' and len(patch['rows'])==2 and patch['base']==original['version']
        assert '\nid:' not in sse_packet(kind,patch).split('data: ',1)[1]
        assert json.loads(sse_packet(kind,patch).split('data: ',1)[1])==patch
        state='stale'
        stalled=await local.read(*key)
        assert stalled['quality']['stale'] and stalled['rows']==second['rows'] and store.reads==2
        assert stream_event(second,stalled)[1]['rows']==[]
        assert stream_event(stalled,stalled) is None
        assert stream_event(None,stalled)[0]=='snapshot'
        store.revision=3
        last=await local.read(*key)
        assert stream_event(stalled,last)[1]['removed']==[key[1]+' 09:31:00']
    asyncio.run(run())


def test_http_contract_is_local_and_rejects_invalid_keys(tmp_path,monkeypatch):
    import httpx
    from fastapi import FastAPI
    from app.routers import chart_feed
    from app.chart_feed.store import ParquetStore

    async def run():
        async def status(code,day):return {'status':'pending'}
        async def forbidden(*args,**kwargs):
            raise AssertionError('A read invoked a collector or provider')
        for name in ('watch','collect_now'):
            monkeypatch.setattr(chart_feed.collector,name,forbidden)
        monkeypatch.setattr(chart_feed.collector.LiangmaiProvider,'get_intraday',forbidden)
        monkeypatch.setattr(chart_feed,'snapshots',LocalSnapshots(ParquetStore(tmp_path),status))
        app=FastAPI()
        app.include_router(chart_feed.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as client:
            r=await client.get('/intraday',params={'code':'600198','date':'2026-01-06'})
            assert r.status_code==200 and r.json()['rows']==[] and r.json()['collection']['status']=='pending'
            assert not list(tmp_path.iterdir())
            for route in ('/intraday','/stream'):
                assert (await client.get(route,params={'code':'abc','date':'2026-01-06'})).status_code==422
                assert (await client.get(route,params={'code':'600198','date':'2999-01-01'})).status_code==422
    asyncio.run(run())


async def test_trend_uses_the_requested_partition_and_only_falls_back_backwards(tmp_path, monkeypatch):
    from app.chart_feed import local_trend
    from app.chart_feed.store import ParquetStore
    from app.chart_feed.validation import validate_session

    code = '000555'
    old, missing, later = '2026-11-02', '2026-11-03', '2026-11-04'
    monkeypatch.setenv('GUANMAI_CHART_ROOT', str(tmp_path))
    monkeypatch.setenv('GUANMAI_MINUTE_ZIP_ROOT', str(tmp_path/'zip'))
    async def calendar():
        return [old, missing, later]
    async def no_archived(*args):
        return None, None, None
    async def no_market(*args):
        return {}
    monkeypatch.setattr(local_trend,'read_market_minutes',no_market)
    monkeypatch.setattr(local_trend, 'local_calendar', calendar)
    monkeypatch.setattr(local_trend, '_archived', no_archived)
    store = ParquetStore()
    for day in (old, later):
        row = dict(code=code, date=day, frequency='5m', time=f'{day} 09:35:00', source='fixture',
                   open=11, high=11, low=11, close=11, previous_close=10, volume_lots=1, amount_yuan=1100)
        store.upsert(validate_session(code, day, '5m', [row]))

    result = await local_trend.local_trend(code, old)
    assert result['cache']['hit'] and result['through_day'] == old
    assert result['days'][0]['items'][0]['pct'] == 10
    assert result['days'][0]['interval'] == 5 and result['gaps']['count'] == 47

    replay = await local_trend.local_trend(code, missing)
    assert replay['day'] == missing and replay['through_day'] == old
    assert replay['status'] == 'partial' and replay['cache']['stale']
    assert replay['gaps']['missing_days'] == [old, missing] and replay['gaps']['count'] == 48

    empty = await local_trend.local_trend('600198', missing)
    assert empty['status'] == 'missing' and empty['gaps']['missing_days'] == [missing]
    closed = await local_trend.local_trend(code, '2026-11-07')
    assert closed['status'] == 'closed' and closed['gaps']['count'] == 0
