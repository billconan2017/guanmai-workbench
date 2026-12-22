"""An archive can complement display history, never historical receipt evidence."""
from collections import Counter
from datetime import datetime
import json

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI

from app.chart_feed.minute_pack import pack_path
from app.chart_feed.models import BarBatch
from app.chart_feed.reader import LocalSnapshots
from app.chart_feed.store import ParquetStore, _SCHEMA
from app.datahub.parquet_query import minute_range
from app.market_hours import time_grid
from app.services.data_evidence import SH
from app.services.strict_replay import StrictReplayError


DAYS = ['2026-07-13', '2026-07-14', '2026-07-15', '2026-07-16', '2026-07-17']
DAY = DAYS[-1]
CODE = '600749'
LANDING = '2026-12-20T11:22:33+08:00'


def candle(code, day, hm, price=10., source='netdisk_zip'):
    return dict(code=code, date=day, frequency='1m', time=f'{day} {hm}:00',
                source=source, open=price, high=price, low=price, close=price,
                previous_close=9.8, volume_lots=1., amount_yuan=price*100)


def publish(root, day=DAY, *, price=10., metadata=None, bad_row=False):
    rows = [candle(code, day, hm, price if code==CODE else 20.)
            for code in ('000001', CODE, '920000') for hm in time_grid(1)]
    if bad_row:
        rows[300]['date'] = DAYS[0]
    receipt = dict(day=day, origin='netdisk_zip', adjustment='n', observed_at=LANDING)
    receipt.update(metadata or {})
    target = pack_path(root, day)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix('.tmp')
    schema = _SCHEMA.with_metadata({b'pack_receipt':json.dumps(receipt).encode()})
    # Groups split a code across boundaries and also contain neighbouring codes.
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), temp, row_group_size=81)
    temp.replace(target)
    return target


def test_partial_native_wins_and_strict_replay_never_uses_supplement(tmp_path):
    store = ParquetStore(tmp_path)
    original = [candle(CODE,DAY,hm,11.,'kline_vip_history') for hm in time_grid(1)[:100]]
    store.upsert(BarBatch(CODE,'1m',original,{'observed_at':DAY+'T15:02:00+08:00'}))
    native = store._path(CODE,DAY,'1m')
    before = native.read_bytes()
    publish(tmp_path)
    rows = store.read_frequency(CODE,DAY,'1m')
    assert len(rows) == 241 and len({r['time'] for r in rows}) == 241
    assert Counter(r['source'] for r in rows) == {'kline_vip_history':100,'netdisk_zip':141}
    assert rows[0]['close'] == 11 and rows[-1]['close'] == 10
    batch = store.read_intraday(CODE,DAY)
    assert batch.quality['observed_kind'] == 'import_time'
    assert batch.quality['observed_at'] == LANDING
    assert batch.rows[-1]['cumulative_amount_yuan'] == 100*1100 + 141*1000
    strict = minute_range(CODE,DAY,DAY,root=tmp_path,asof=LANDING,strict=True)
    assert len(strict) == 100 and {r['source'] for r in strict} == {'kline_vip_history'}
    assert native.read_bytes() == before


def test_pack_only_is_posthoc_and_symbol_date_scoped(tmp_path):
    publish(tmp_path,DAYS[-2])
    target = publish(tmp_path)
    rows = minute_range(CODE,DAYS[-2],DAY,root=tmp_path,asof=DAY+'T09:34:20+08:00')
    assert len(rows) == 241+5 and rows[-1]['time'] == DAY+' 09:34:00'
    assert {r['close'] for r in rows} == {10.}
    assert not minute_range('002000',DAY,DAY,root=tmp_path)
    assert not minute_range(CODE,DAY,DAY,root=tmp_path,frequency='5m')
    with pytest.raises(StrictReplayError,match='import_time'):
        minute_range(CODE,DAY,DAY,root=tmp_path,strict=True,asof='2028-05-01T15:00:00+08:00')
    with target.open('rb') as src, pytest.raises(StrictReplayError,match='import_time'):
        minute_range(CODE,DAY,DAY,root=tmp_path,strict=True,asof=LANDING,opened=src)


@pytest.mark.parametrize('bad', [
    {'metadata':{'adjustment':'f'}}, {'metadata':{'day':DAYS[0]}},
    {'metadata':{'observed_at':'2026-07-17'}}, {'bad_row':True},
])
def test_bad_pack_cannot_hide_or_overwrite_native(tmp_path,bad):
    store = ParquetStore(tmp_path)
    store.upsert(BarBatch(CODE,'1m',[candle(CODE,DAY,'09:31',11.,'kline_vip_history')],
                          {'observed_at':DAY+'T15:02:00+08:00'}))
    publish(tmp_path,**bad)
    assert [r['close'] for r in store.read_intraday(CODE,DAY).rows] == [11.]


async def test_real_http_readers_share_pack_and_detect_atomic_replacement(tmp_path,monkeypatch):
    from app.chart_feed import local_minutes, local_trend, minute_provenance, period_cache
    from app.routers import chart_feed, workbench

    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    store = ParquetStore()
    async def empty(*args):
        return {}
    async def window(*args):
        return 'open', DAYS, None
    def forbidden(*args,**kwargs):
        raise AssertionError('complete pack should require no ZIP, PG or provider fallback')
    monkeypatch.setattr(chart_feed,'snapshots',LocalSnapshots(store,empty,probe_seconds=0))
    monkeypatch.setattr(local_trend,'read_market_minutes',empty)
    monkeypatch.setattr(minute_provenance,'chart_provenance',empty)
    monkeypatch.setattr(local_minutes,'window',window)
    monkeypatch.setattr(local_minutes,'_archive',forbidden)
    monkeypatch.setattr(local_minutes.local_zip,'read_bars',forbidden)
    cache = period_cache.PeriodCache(gateway=object(),clock=lambda:datetime(2026,12,20,tzinfo=SH))
    monkeypatch.setattr(period_cache,'resolve_period',cache.resolve)
    app = FastAPI()
    app.include_router(chart_feed.router)
    app.include_router(workbench.router)
    for day in DAYS:
        publish(store.root,day)
    url = '/api/workbench/chart-period/' + CODE
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local') as http:
        first = (await http.get('/intraday',params={'code':CODE,'date':DAY})).json()
        assert len(first['rows']) == 241 and first['quality']['observed_kind'] == 'import_time'
        for period, count in [('trend',1),('five',5)]:
            response = await http.get(url,params={'day':DAY,'period':period})
            assert response.status_code == 200 and response.headers['X-Data-Gaps'] == '0'
            body = response.json()
            assert body['status'] == 'ready' and len(body['days']) == count
            assert all(len(d['items']) == 241 and d['source'] == 'netdisk_zip' for d in body['days'])
        publish(store.root,price=12.)
        second = (await http.get('/intraday',params={'code':CODE,'date':DAY})).json()
        assert first['version'] != second['version'] and second['rows'][0]['close'] == 12.
        five = (await http.get(url,params={'day':DAY,'period':'five'})).json()
        assert five['days'][-1]['items'][0]['c'] == 12.
    assert not cache.tasks and cache.upstream_calls == 0
    await cache.close()


def test_visible_single_gap_in_historical_archive(tmp_path):
    store = ParquetStore(tmp_path)
    rows = [candle(CODE,DAY,hm) for hm in time_grid(1) if hm!='09:31']
    native = [dict(candle(CODE,DAY,hm),frequency='5m') for hm in time_grid(5)]
    store.upsert(BarBatch(CODE,'5m',native,{'observed_at':LANDING}))
    store.upsert(BarBatch(CODE,'1m',rows,{'observed_at':LANDING,'observed_kind':'import_time'}),
                 import_stamp={'observed_kind':'import_time','origin':'netdisk_zip','observed_at':LANDING})
    chosen=store.read_intraday(CODE,DAY)
    assert chosen.frequency=='1m'
    assert chosen.quality['missing_times']==['09:31']
    assert len(store.read_frequency(CODE,DAY,'5m'))==48
