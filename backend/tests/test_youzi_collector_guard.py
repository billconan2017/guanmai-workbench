"""Live clock, funding merge and scheduler guards without network or production database."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock

import pytest
from app.chart_feed import collector
from app.chart_feed.store import ParquetStore
from app.services import workbench
from app.services.data_evidence import SH
from app.youzi import local_panels, market, service as svc

DAY='2026-12-21'
AT=datetime.fromisoformat(DAY+'T10:00:00+08:00')


@pytest.fixture
def frozen(monkeypatch):
    monkeypatch.setattr(svc,'datetime',SimpleNamespace(now=lambda tz:AT))
    save=AsyncMock(return_value={'status':'ready'})
    monkeypatch.setattr(workbench,'save_evidence',save)
    monkeypatch.setattr(svc,'_fund_write',asyncio.Lock())
    return save


async def test_auction_not_ready_before_verified_archive(frozen,monkeypatch):
    clean=dict(code='600519',uptime=DAY+' 09:26:30')
    reply=dict(ok=True,data=[clean,dict(code='600525',uptime='2026-12-18 09:26:00')])
    monkeypatch.setattr(svc.youzi,'call',AsyncMock(return_value=reply))
    assert not (await svc.auction_snapshot(DAY,True))['ok']
    frozen.assert_not_awaited()
    reply['data']=[clean]
    monkeypatch.setattr(svc,'_auction_view',lambda rows,*args:dict(ok=True,rows=rows,summary={},uptime=clean['uptime']))
    frozen.return_value={'status':'error'}
    assert not (await svc.auction_snapshot(DAY,True))['ok']
    frozen.return_value={'status':'ready'}
    assert (await svc.auction_snapshot(DAY,True))['ok']


async def test_snapshot_drops_future_and_mixed_day(frozen,monkeypatch):
    reply=dict(ok=True,data=[dict(code='600519',uptime=t) for t in
        ('2026-12-18 15:00:00',DAY+' 10:03:00',DAY+' 09:56:00',DAY+' 09:55:00')])
    monkeypatch.setattr(svc,'call_retry',AsyncMock(return_value=reply))
    out=await svc.realtime_daily_snapshot(DAY,True)
    assert out['count']==1 and out['payload'][0]['t']==DAY+' 09:56:00'
    reply['data']=reply['data'][:2]
    assert (await svc.realtime_daily_snapshot(DAY,True))['status']=='empty'
    assert frozen.await_count==1


async def test_archive_serialized_union_and_no_partial_erase(frozen,monkeypatch):
    saved={}
    async def save(api,day,payload):
        await asyncio.sleep(.01)
        saved.update(payload['data']['series'])
        return {'status':'ready'}
    frozen.side_effect=save
    monkeypatch.setattr(svc,'_read_fund_1min_archive',AsyncMock(side_effect=lambda day:dict(saved)))
    def point(t,n):
        return dict(t=DAY+' '+t,date=DAY,main=n)
    await asyncio.gather(*[svc._write_fund_1min_archive(DAY,{c:rows}) for c,rows in [
        ('600519',[point('09:31',4),point('09:33',11)]),
        ('000001',[point('09:31',3)]),
        ('600519',[point('09:32',5),point('09:33',None)])]])
    assert len(saved)==2 and [r['main'] for r in saved['600519']]==[4,5,11]
    assert [r.get('main_delta') for r in saved['600519']]==[None,1,6]
    await svc._write_fund_1min_archive(DAY,{'600519':[point('09:31',4)]})
    assert frozen.await_count==3


async def test_funding_no_lookahead(frozen,monkeypatch):
    data=[dict(代码='600519',日期=DAY,时间=DAY+' 10:01',主力净流入=200)]
    monkeypatch.setattr(svc,'call_retry',AsyncMock(return_value=dict(ok=True,data=data)))
    assert (await svc.fund_1min(['600519']))['status']=='missing'
    frozen.assert_not_awaited()


@pytest.fixture
def worker(monkeypatch,tmp_path):
    c=collector.Collector(store=ParquetStore(tmp_path/'bars'),clock=lambda:AT.replace(hour=22))
    monkeypatch.setattr(c,'_elect',lambda:True)
    monkeypatch.setattr(c,'_calendar',AsyncMock(return_value=[DAY]))
    return c


async def test_late_collection_only_missing_sectors(worker,monkeypatch):
    monkeypatch.setattr(local_panels,'sector_fund',AsyncMock(side_effect=[dict(status='ready'),dict(status='missing')]))
    fetch=AsyncMock(return_value=dict(status='ready'))
    monkeypatch.setattr(market,'sector_fund',fetch)
    await worker.youzi_sector_fund()
    fetch.assert_awaited_once_with('concept',DAY,refresh=True)


async def test_no_candidate_cutoff(worker,monkeypatch):
    symbols=[str(600000+i) for i in range(53)]
    @asynccontextmanager
    async def connect():
        query=Mock()
        query.scalars.return_value.all.return_value=symbols
        yield SimpleNamespace(execute=AsyncMock(return_value=query))
    monkeypatch.setattr(collector,'engine',SimpleNamespace(connect=connect))
    call=AsyncMock(side_effect=[dict(status='ready'),TimeoutError(),dict(status='ready')])
    monkeypatch.setattr(svc,'fund_1min',call)
    await worker.youzi_fund_1min()
    assert [len(a.args[0]) for a in call.await_args_list]==[20,20,13]
    assert sum([a.args[0] for a in call.await_args_list],[])==symbols


async def test_local_panel_shows_excluded_counts_and_retries_partial(worker,monkeypatch):
    rows=[dict(code='885001',date=DAY,update_time=DAY+' 16:10:00',net=3)]
    api=market.SECTOR_FUND_ARCHIVE_API['concept']
    saved=dict(rows=rows,source_date=DAY,rejected={'source_clock':1})
    body=local_panels._day_view(saved,DAY,api,'concept')
    assert body['status']=='ready' and body['coverage_status']=='partial'
    assert body['rejected']=={'source_clock':1}
    monkeypatch.setattr(local_panels,'sector_fund',AsyncMock(side_effect=[dict(status='ready'),body]))
    fetch=AsyncMock(return_value=dict(status='ready'))
    monkeypatch.setattr(market,'sector_fund',fetch)
    await worker.youzi_sector_fund()
    fetch.assert_awaited_once_with('concept',DAY,refresh=True)
