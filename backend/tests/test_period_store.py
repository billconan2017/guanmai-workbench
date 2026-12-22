from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json

import pyarrow.parquet as pq
import pytest

from app.chart_feed.period_store import PeriodStore


CODE, DAY = '000555', '2026-12-08'
T0 = datetime(2026, 12, 8, 3, tzinfo=timezone.utc)
SOURCE = {'source': 'upstream', 'source_api': 'kline_history'}


def test_lossless_nested_days_restart_and_manifest(tmp_path):
    store = PeriodStore(tmp_path)
    shape = {'t': DAY + 'T10:00:00+08:00', 'time': '10:00', 'c': 13.04, 'v': 0,
             'pc': None, 'exact_count': 2**54+1, 'vendor': {'k': [False, '03', None]}}
    payload = {'code': CODE, 'day': DAY, 'status': 'partial', 'through_day': DAY,
               'days': [{'day': '2026-12-07', 'items': [], 'missing_times': ['09:31']},
                        {'day': DAY, 'items': [shape], 'previous_close': 12.97}]}
    assert store.write(CODE, 'five', DAY, payload, fetched_at=T0, **SOURCE,
                       missing_days=['2026-12-07'], supplemented_days=[DAY]) == 1
    target = tmp_path / CODE / 'five' / ('anchor=' + DAY + '.parquet')
    assert target.is_file()
    data, manifest = PeriodStore(tmp_path).read(CODE, 'five', DAY)
    assert json.dumps(data, sort_keys=True) == json.dumps(payload, sort_keys=True)
    assert json.loads(target.with_suffix('.manifest.json').read_text()) == manifest
    assert manifest['bar_count'] == 1 and manifest['through_day'] == DAY
    assert manifest['supplemented_days'] == [DAY] and manifest['missing_days'] == ['2026-12-07']
    assert manifest['fetched_at'] == '2026-12-08T11:00:00+08:00'
    assert manifest['source_api'] == 'kline_history' and manifest['schema_version'] == 2 and manifest['layout'] == 'five_days'
    with target.open('rb') as f:
        rows = pq.ParquetFile(f).read(columns=['code','trade_day','minute','c']).to_pylist()
    assert rows == [{'code': CODE, 'trade_day': DAY, 'minute':'10:00', 'c': 13.04}]


def test_idempotent_renewal_late_writer_and_unique_key(tmp_path):
    store = PeriodStore(tmp_path)
    row = {'t': DAY, 'c': 12}
    payload = {'items': [row], 'fetched_at': T0, 'asof': date.fromisoformat(DAY)}
    key = (CODE, 'day', DAY)
    assert store.write(*key, payload, fetched_at=T0, **SOURCE) == 1
    first = store.version(*key)
    assert store.write(*key, payload, fetched_at=T0+timedelta(seconds=5), **SOURCE) == 0
    renewed = store.version(*key)
    assert renewed[:3] == first[:3] and renewed != first
    assert store.write(*key, {'items':[dict(row,c=8)]}, fetched_at=T0, **SOURCE) == 0
    assert store.read(*key)[0] == {'items':[row], 'fetched_at':T0.isoformat(), 'asof':DAY}
    assert store.write(*key, {'items':[dict(row,c=14)]}, fetched_at=T0+timedelta(minutes=1), **SOURCE) == 1
    assert store.read(*key)[0]['items'] == [dict(row,c=14)]
    assert store.write(*key, {'items':[row,row]}, fetched_at=T0+timedelta(minutes=2), **SOURCE) == 1
    assert store.read(*key)[0]['items'] == [row]
    with pytest.raises(ValueError, match='冲突'):
        store.write(*key, {'items':[row, dict(row,c=80)]}, **SOURCE)
    assert store.read(*key)[0]['items'] == [row]


def test_generation_pinning_during_failed_sidecar_publication(tmp_path, monkeypatch):
    import app.chart_feed.period_store as ps
    store = PeriodStore(tmp_path)
    key = (CODE, '1h', DAY)
    old = {'items':[{'t':DAY+' 10:30:00', 'c':1}], 'note':'old'}
    current = {'items':[{'t':DAY+' 10:30:00', 'c':2}], 'note':'new'}
    store.write(*key, old, fetched_at=T0, **SOURCE)
    replace = ps.os.replace
    def interrupted(source, target):
        if str(target).endswith('.manifest.json'):
            raise OSError('test crash')
        replace(source, target)
    with monkeypatch.context() as m:
        m.setattr(ps.os, 'replace', interrupted)
        with pytest.raises(OSError, match='test crash'):
            store.write(*key, current, fetched_at=T0+timedelta(seconds=5), **SOURCE)
    data, meta = PeriodStore(tmp_path).read(*key)
    assert data == current and meta['fetched_at'].endswith('11:00:05+08:00')
    assert not list(tmp_path.rglob('.period-*'))


def test_old_views_are_distinct_and_cache_cannot_touch_minute_partitions(tmp_path, monkeypatch):
    monkeypatch.setenv('GUANMAI_CHART_ROOT', str(tmp_path))
    store = PeriodStore()
    assert store.root == tmp_path / 'chart_period'
    assert store.version(CODE,'week',DAY) is None and not store.root.exists()
    assert store.read(CODE,'week',DAY) is None and not store.root.exists()
    for view in ('latest','signal'):
        payload = {'view': view, 'items':[{'t':DAY, 'source':view}]}
        store.write(CODE,'week',DAY,payload,view=view,**SOURCE)
    assert store.entries() == 2
    assert store.read(CODE,'week',DAY)[0]['view'] == 'latest'
    assert store.read(CODE,'week',DAY,view='signal')[0]['view'] == 'signal'
    assert list(tmp_path.iterdir()) == [store.root]
    for key in [('../abc','five',DAY), (CODE,'../5m',DAY), (CODE,'5m','../2026')]:
        with pytest.raises(ValueError):
            store.read(*key)


def test_no_mixed_generations_across_parallel_writers(tmp_path):
    store = PeriodStore(tmp_path)
    key = (CODE, '4h', DAY)
    def save(k):
        payload = {'items':[{'t':DAY+' 15:00:00','c':k}], 'revision':k}
        store.write(*key,payload,fetched_at=T0+timedelta(seconds=k),**SOURCE)
        data,meta = store.read(*key)
        assert data['revision'] == data['items'][0]['c'] == datetime.fromisoformat(meta['fetched_at']).second
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(save, [1,4,2,8,3,12,6,11,10,9,7,5]))
    assert store.read(*key)[0]['revision'] == 12

def test_five_day_minutes_have_session_keys_and_period_bars_keep_native_timestamp(tmp_path):
    store = PeriodStore(tmp_path)
    previous = '2026-12-07'
    days = [{'day': previous, 'items': [{'time':'09:31', 'c':12.1}], 'previous_close':12.0},
            {'day': DAY, 'items': [{'time':'09:31', 'c':12.5}], 'previous_close':12.3}]
    assert store.write(CODE, 'five', DAY, {'days':days}, **SOURCE) == 2
    assert store.read(CODE,'five',DAY)[0]['days'] == days
    with store.path(CODE, 'five',DAY).open('rb') as f:
        parquet = pq.ParquetFile(f)
        assert 'bar_time' not in parquet.schema_arrow.names
        assert parquet.read(columns=['trade_day','minute']).to_pylist() == [
            {'trade_day':previous,'minute':'09:31'}, {'trade_day':DAY,'minute':'09:31'}]
    for period, stamp, minute in [('day', DAY, None), ('1h',DAY+' 10:30:00','10:30')]:
        assert store.write(CODE,period,DAY, {'items':[{'t':stamp, 'c':12}]}, **SOURCE) == 1
        data,meta = store.read(CODE,period,DAY)
        assert data['items'][0]['t'] == stamp and meta['layout'] == 'period_bars'
        with store.path(CODE,period,DAY).open('rb') as f:
            parquet = pq.ParquetFile(f)
            assert parquet.read(columns=['trade_day','bar_time','minute']).to_pylist() == [
                {'trade_day':DAY, 'bar_time':stamp, 'minute':minute}]
