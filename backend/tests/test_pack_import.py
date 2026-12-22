"""Prevent duplicate sessions, wrong-date imports and accidental promotion into strict replay."""
from pathlib import Path
from zipfile import ZipFile
import pytest

from app.chart_feed.minute_pack import read_packed
from app.market_hours import time_grid
from app.services import derive

DAY = '2026-07-13'


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from scripts import pack_native_minutes, repair_packed_gaps
    return pack_native_minutes, repair_packed_gaps


def test_pack_receipt_close_grid_reentry_and_derive(tmp_path, cli):
    pack, _ = cli
    store = derive.WAREHOUSE/'date=2026-07-13'
    store.mkdir(parents=True)
    (store/'600001-5m.parquet').touch()
    monthly = tmp_path/'沪深股票'/'每日更新'/'1分钟'/'2026-07'
    monthly.mkdir(parents=True)
    def write(times):
        with ZipFile(monthly/'20260713_1min.zip','w') as z:
            z.writestr('sh600001.csv',','.join(pack.FIELDS)+'\n'+''.join(
                f'2026/07/13 {hm},sh600001,10,10,10,10,1,1000\n' for hm in times))
    write(time_grid(1))
    rec = pack.pack(DAY, derive.WAREHOUSE, tmp_path)
    assert rec['symbols']==1 and rec['rows']==241
    assert pack.pack(DAY, derive.WAREHOUSE, tmp_path)['skipped']
    assert len(read_packed(derive.WAREHOUSE,'600001',DAY)[0])==241
    info=derive.rebuild_day(DAY,('5m',))['periods']['5m']
    assert info['rows']==48 and info['full_1m_symbols']==1 and info['archive_minutes']==241
    write(time_grid(1)[:-1])
    with pytest.raises(ValueError,match='coverage regression'):
        pack.pack(DAY, derive.WAREHOUSE, tmp_path)
    assert len(read_packed(derive.WAREHOUSE,'600001',DAY)[0])==241


def test_tick_repair_requires_matching_date_price_and_size(cli):
    _, repair = cli
    raw=dict(代码='bj920000',时间='2026/07/13 09:31',开盘价='10',收盘价='11',成交量='2',成交额='2100')
    ticks=[dict(d=DAY,p=10,t='09:30:01',v=100),dict(d=DAY,p=11,t='09:30:55',v=100)]
    def merge(data):
        return repair.bj_first('920000',DAY,raw,data)
    assert merge(ticks)['source']=='market_tick_bj_history'
    for invalid in [{'d':'2026-07-14'}, {'p':10.5}, {'v':600},{'t':'09:31:00'}]:
        assert merge([ticks[0],dict(ticks[1],**invalid)]) is None
