"""HTTP tests run entirely on disposable warehouse paths from conftest."""
from unittest.mock import AsyncMock
import asyncio

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from app.main import app
from app.services import derive, panel_delivery, derived_delivery

DAY='2026-12-18'


def sample():
    part=derive.WAREHOUSE/f'date={DAY}'
    part.mkdir(parents=True)
    rows=[dict(code='000001',date=DAY,time=f'{DAY} 09:{m}:00',frequency='1m',open=10.,high=11.,
               low=9.,close=10.,volume_lots=1.,amount_yuan=1000.,source='kline_vip_history')
          for m in range(31,36)]
    pq.write_table(pa.Table.from_pylist(rows),part/'000001-1m.parquet')


@pytest.mark.parametrize('surface',['live','review','workbench'])
async def test_local_shapes_metadata_and_http_validator(surface):
    sample()
    derive.rebuild_day(DAY,('5m',))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as client:
        url=f'/api/{surface}/kline/000001?day={DAY}&period=5m'
        first=await client.get(url)
        assert first.status_code==200
        assert first.json()['items']==[[DAY+' 09:35:00',10,11,9,10,5]]
        assert first.json()['gaps']['count']==47 and first.headers['x-data-gaps']=='47'
        assert 'immutable' in first.headers['cache-control']
        assert (await client.get(url,headers={'If-None-Match':first.headers['etag']})).status_code==304
        obj=await client.get(url+'&format=obj')
        assert obj.headers['etag']!=first.headers['etag']
        assert obj.json()['items'][0]['src']=='kline_vip_history'
        for kind in ('breadth','classify','snapshot'):
            response=await client.get(f'/api/{surface}/{kind}/{DAY}')
            assert response.status_code==200 and response.json()['status']=='missing'
        for bad in ('000001.SH','000001x','../1','00000!',"00000'"):
            assert (await client.get(url.replace('000001',bad))).status_code in (422,404)


async def test_cold_archive_one_background_build():
    sample()
    results=await asyncio.gather(*(derived_delivery.kline('000001',DAY,'5m') for _ in range(10)))
    assert any(r['status']=='warming' for r in results)
    assert len(derived_delivery._builds)<=1
    await asyncio.gather(*derived_delivery._builds.values())
    assert (await derived_delivery.kline('000001',DAY,'5m'))['cache']['hit']


async def test_no_unapproved_passthrough_and_durable_cache(monkeypatch):
    call=AsyncMock(return_value=dict(ok=True,status='ready',rows=[{'t':DAY,'close':1}],source='youzi'))
    with pytest.raises(ValueError):
        await panel_delivery.deliver('intraday',['000001'],call,wait=True)
    args=['881126','1d',120,'0']
    result=await asyncio.gather(*(panel_delivery.deliver('sector-kline',args,call,wait=True) for _ in range(6)))
    assert all(r['rows'] for r in result) and call.await_count==1
    assert panel_delivery.cached_sector('881126','1d',120)['as_of']==DAY
    hit=await panel_delivery.deliver('sector-kline',args,call,wait=True)
    assert not hit['fetched_live'] and call.await_count==1
    assert not panel_delivery.cached_sector('881126','1d',119)
