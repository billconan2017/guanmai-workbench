"""Independent amount evidence must not create shares or enter strict replay."""
from datetime import datetime
import json
from pathlib import Path
from zipfile import ZipFile

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.chart_feed import turnover
from app.chart_feed.minute_pack import pack_path, supplement
from app.chart_feed.store import ParquetStore, _SCHEMA
from app.datahub.parquet_query import minute_range
from app.market_hours import time_grid
from app.services import derive, five_day_chart
from app.services.data_evidence import SH
from app.services.strict_replay import StrictReplayError

DAY = '2026-07-13'
CODE = '600001'
STAMP = '2026-12-20T11:22:33+08:00'


@pytest.fixture
def repair(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from scripts import repair_minute_turnover
    return repair_minute_turnover


def test_physical_bounds_never_estimate_lots():
    check = dict(five=True, bucket_volume=True, bucket_amount=True, day_volume=True, day_amount=True)
    def assess(v,a):
        return turnover.check_values((10,10,10,10,v,a), **check)
    assert assess(0, 20) == (None,20,'rounded_lots',2)
    assert assess(0, 0) == (0,0,'zero_pair',None)
    assert assess(10, 10000) == (10,10000,'bucket',None)
    assert assess(0, 1002) is None
    assert assess(1, 0) is None
    assert assess(10, 100) is None
    assert assess(-1, 20) is None
    assert assess(0, float('nan')) is None
    check.update(bucket_amount=False,day_volume=False)
    assert assess(10, 10000) is None


def fixture_files(root, zip_root):
    path = pack_path(root, DAY)
    path.parent.mkdir(parents=True)
    receipt = dict(day=DAY, origin='netdisk_zip', adjustment='n', observed_at=STAMP)
    schema = _SCHEMA.with_metadata({b'pack_receipt':json.dumps(receipt).encode()})
    rows = [dict(code=CODE, date=DAY, frequency='1m', time=f'{DAY} {hm}:00',
                 source='netdisk_zip', open=10.,high=10.,low=10.,close=10.,
                 volume_lots=None if i in (1,2) else 1.,amount_yuan=None if i in (1,2) else 1000.)
            for i,hm in enumerate(time_grid(1))]
    pq.write_table(pa.Table.from_pylist(rows,schema=schema),path)
    for n in [1,5]:
        folder=zip_root/'沪深股票'/'每日更新'/f'{n}分钟'/DAY[:7]
        folder.mkdir(parents=True)
        data=['时间,代码,开盘价,最高价,最低价,收盘价,成交量,成交额']
        for i, hm in enumerate(time_grid(n)):
            v,a=(0,20) if n==1 and i==1 else (5,5020) if n==5 and i==0 else (n,n*1000)
            data.append(f'{DAY} {hm},sh{CODE},10,10,10,10,{v},{a}')
        with ZipFile(folder/f'20260713_{n}min.zip','w') as z:
            z.writestr(f'sh{CODE}.csv','\n'.join(data))
    return path,rows


def test_display_patch_idempotent_inert_on_source_edits_and_strict_replay(repair,tmp_path,monkeypatch):
    root=tmp_path/'chart_bars'
    monkeypatch.setattr(derive,'WAREHOUSE',root)
    monkeypatch.setattr(derive,'DERIVED',tmp_path/'derived')
    pack,rows=fixture_files(root,tmp_path)
    original=pack.read_bytes()
    with duckdb.connect() as db:
        args=(db,root,tmp_path,DAY,{'600001.SH':(10,10,10,10,24002,240020)})
        assert repair.repair(*args)['continuous']==2
        assert not turnover.path_for(root,DAY).exists()
        assert not repair.repair(*args,publish=True)['skipped']
        assert repair.repair(*args,publish=True)['skipped']
    assert pack.read_bytes()==original
    batch=ParquetStore(root).read_intraday(CODE,DAY)
    assert batch.quality['observed_kind']=='import_time'
    assert batch.rows[1]['volume_lots'] is None and batch.rows[1]['amount_yuan']==20
    assert batch.rows[1]['candidate_shares']==2
    assert batch.rows[2]['volume_lots']==1 and batch.rows[2]['avg_price'] is None
    for changed in (dict(close=9),dict(source='liangmai'),dict(amount_yuan=11)):
        data=[dict(row,**changed) for row in rows]
        assert supplement(root,CODE,DAY,data)==(data,None)
    with pytest.raises(StrictReplayError):
        minute_range(CODE,DAY,DAY,strict=True,asof=STAMP,root=root)
    result=derive.rebuild_day(DAY,('5m','15m'))
    assert result['periods']['5m']['confirmed_by_5m']==1
    for period,qty in [('5m',5),('15m',15)]:
        first=derive.read_bars(DAY,period,CODE)[0]
        assert first['volume']==qty and first['amount']==qty*1000+20
        assert not first['volume_incomplete'] and 'native_5m_lots' in first['src']
    # Even one unrelated change in the same roll-up invalidates the 5m proof.
    table=pq.ParquetFile(pack).read()
    rows[3]['volume_lots']=2
    pq.write_table(pa.Table.from_pylist(rows,schema=table.schema),pack)
    assert derive.rebuild_day(DAY,('5m',))['periods']['5m']['confirmed_by_5m']==0
    assert derive.read_bars(DAY,'5m',CODE)[0]['volume_incomplete']


def test_malformed_receipt_and_cross_day_correction_cannot_mask_original(tmp_path):
    path,rows=fixture_files(tmp_path/'bars',tmp_path)
    path.with_name('turnover.parquet').write_bytes(b'invalid')
    assert supplement(tmp_path/'bars',CODE,DAY,rows)==(rows,None)


def test_five_day_rechecks_keep_turnover_without_fabricating_vwap():
    now=datetime.fromisoformat(STAMP).astimezone(SH)
    raw=[dict(t=f'{DAY} 09:3{i}:00',o=10,h=10,l=10,c=10,a=20,v=None,
              turnover_evidence='rounded_lots',reported_lots=0) for i in (0,1)]
    by_time=five_day_chart.bars_by_day(raw,[DAY],1,now)[DAY]
    out=five_day_chart.session_rows(DAY,by_time,1,now,9,'prior')
    assert all(b['a']==20 and b['reported_lots']==0 and b['v'] is b['avg_price'] is None
               for b in out['items']) and len(out['items'])==2


def test_disputes_are_scoped_to_original_display_only(tmp_path):
    root = tmp_path/'chart_bars'
    flag = tmp_path/'derived/minute_recheck'/DAY/'disputed.json'
    flag.parent.mkdir(parents=True)
    flag.write_text(json.dumps(dict(day=DAY,reference='fuyao',adjustment='n',codes=[CODE])))
    for row in (dict(days=[dict(day=DAY,source='netdisk_zip')]),
                dict(items=[dict(t=DAY+' 14:55:00',source='netdisk_zip+native_5m_lots')])):
        assert turnover.annotate_review(row,CODE,root)['unverified_days']==[DAY]
        assert turnover.annotate_review(row,'600003',root)==row and 'unverified_days' not in row
    fixed=dict(days=[dict(day=DAY,source='liangmai_rechecked')])
    assert turnover.annotate_review(fixed,CODE,root)==fixed
