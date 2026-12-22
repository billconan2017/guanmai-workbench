from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.chart_feed.collector import Collector
from app.chart_feed import sector_members as sm
from app.routers.workbench import sector_members

DAY='2026-12-11'
STAMP=DAY+'T09:28:01+08:00'


def store_for(tmp_path):
    store = sm.SnapshotStore(tmp_path)
    sector = dict(code='BK1326', kind='industry', name='半导体设备')
    rows = [dict(dm='002001',mc='示例',hy='半导体设备'),dict(dm='000002',mc='其他',hy='半导体')]
    panels = {
        'auction-review': SimpleNamespace(body=dict(sectors=[{'code':'880424'},{'code':'880452'}])),
        'capital-flow': SimpleNamespace(body=dict(sectors=[sector])),
        'mood-snapshot': SimpleNamespace(sources={api:(rows,STAMP) for api in sm.POOLS}),
    }
    store.read = lambda key, day: panels.get(key) if day == DAY else None
    return store


def test_industry_overlap_is_partial_and_cannot_be_reused_for_concepts(tmp_path):
    store = store_for(tmp_path)
    body = sm.get_members(DAY,'industry','BK1326',store)
    assert body['status']=='partial' and body['items']==[dict(code='002001',name='示例')]
    assert '股池' in body['label']
    assert sm.get_members(DAY,'concept','BK1326',store)['status']=='missing'
    assert sm.get_members('2026-12-10','industry','BK1326',store)['status']=='missing'


async def test_auction_capture_resumes_without_reusing_wrong_day_or_board(tmp_path, monkeypatch):
    monkeypatch.setattr(sm.audit_samples,'read',lambda *args:None)
    store=store_for(tmp_path)
    def record(board,day=DAY):
        return dict(ok=True,data=[dict(bkCode=board,date=day,code='000888',name='示例')])
    remote = AsyncMock(side_effect=[record('880424'),record('880452','2026-12-10'),
                                    record('880424'),record('880452')])
    async def run():
        return await sm.capture(DAY,store,remote,interval=0)
    assert (await run())['missing']==['880452']
    assert (await run())['verified']==1
    assert (await run())['verified']==2
    assert (await run())['calls']==0
    assert remote.await_count==4
    panel=sm.get_members(DAY,'auction','880424',sm.SnapshotStore(tmp_path))
    assert panel['status']=='ready' and panel['items'][0]['code']=='000888'
    assert sm.get_members('2026-12-10','auction','880424',store)['status']=='missing'


async def test_auction_capture_stops_on_429(tmp_path,monkeypatch):
    monkeypatch.setattr(sm.audit_samples,'read',lambda *args:None)
    remote=AsyncMock(return_value={'ok':False,'code':429})
    result=await sm.capture(DAY,store_for(tmp_path),remote,interval=0)
    assert result['calls']==1 and result['verified']==0 and result['missing']==['880424','880452']


async def test_member_route_rejects_mixed_namespaces():
    with pytest.raises(HTTPException):
        await sector_members(datetime.fromisoformat(DAY).date(),'auction','BK1326')


async def test_member_task_never_polls_during_auction_or_holiday(monkeypatch):
    capture=AsyncMock()
    # archive_auction_members binds both helpers from the module at call time;
    # patch both so the 15:55 branch never reaches a real gateway or database.
    monkeypatch.setattr(sm,'capture',capture)
    monkeypatch.setattr(sm,'preserve_late_boards',AsyncMock())
    fixed=SimpleNamespace(_elect=lambda:True,_calendar=AsyncMock(return_value=[DAY,'2026-12-14']))
    for stamp in ['2026-12-10T09:27:00','2026-12-13T15:55:00',DAY+'T09:20:00',DAY+'T09:30:00']:
        fixed.clock=lambda:datetime.fromisoformat(stamp).replace(tzinfo=sm.SH)
        await Collector.archive_auction_members(fixed)
    assert capture.await_count==0
    for stamp in [DAY+'T09:27:00',DAY+'T15:55:00']:
        await Collector.archive_auction_members(fixed)
    assert capture.await_count==2


def test_board_codes_are_not_stock_codes_and_missing_names_use_dated_directory(tmp_path):
    rows=[{'code':'002935','date':DAY,'bkCode':'4670889'}]
    items=sm._auction_rows(rows,DAY,'4670889',{'002935':'示例'})
    assert items==[dict(code='002935',name='示例',name_source='basic_stock_list')]
    assert not sm._auction_rows(rows,'2026-12-10','4670889')
    store=store_for(tmp_path)
    path=sm._late_path(store,DAY)
    path.parent.mkdir(parents=True,exist_ok=True)
    sm.pq.write_table(sm.pa.Table.from_pylist([
        dict(day=DAY,code='4670889',received_at=DAY+'T09:30:52+08:00'),
        dict(day=DAY,code='880424',received_at=DAY+'T09:32:00+08:00'),
        dict(day='2026-12-10',code='55555555',received_at='2026-12-10T09:31:00+08:00')
    ]),path)
    assert [r['code'] for r in sm.late_boards(DAY,[{'code':'880424'}],store)]==['4670889']
