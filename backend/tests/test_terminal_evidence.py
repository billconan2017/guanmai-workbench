from datetime import datetime
from unittest.mock import AsyncMock

import pyarrow as pa
import pyarrow.parquet as pq

from app.services import terminal_evidence as te


DAY = '2025-09-30'
PREV = '2025-09-29'


def test_index_requires_separate_exact_symbol_and_previous_session(tmp_path, monkeypatch):
    monkeypatch.setattr(te, 'INDEX_DIR', tmp_path)
    assert te._benchmark('000001')[0] == '399001'
    assert te._benchmark('600198')[0] == '000001'
    assert te._benchmark('920111')[0] is None
    for d, freq, price in ((DAY, '5m', 101), (PREV, '1d', 100)):
        folder = tmp_path / ('date=' + d)
        folder.mkdir()
        row = dict(code='000001', date=d, source='idx_bars_history', frequency=freq,
                   close=price, time=d+' 15:00:00')
        other = dict(row, source='kline_history', close=999)
        pq.write_table(pa.Table.from_pylist([row, other]), folder/('000001-'+freq+'.parquet'))
    assert te._index('000001', '上证指数', DAY, PREV)['points'] == {'15:00': 1}
    result = te._index('000001', '上证指数', DAY, PREV)
    assert (result['day'],result['at'],result['last']) == (DAY,'15:00',101)
    assert te._index('000001', '上证指数', DAY, '2025-09-28') is None


def test_events_keep_audit_time_not_trigger_bar_and_do_not_relabel_waiting():
    first = DAY+'T10:07:01+08:00'
    events = te._timeline(DAY, [('002570', DAY+'T09:26:30+08:00', 'morning_dynamic_v2')], [
        ('002570', DAY+'T09:31:01+08:00', 'expired', 'expired', None, False, None),
        ('002570', first, 'risk', 'confirmed', '市场受阻', False, None),
        ('002570', DAY+'T10:08:04+08:00', 'risk', 'confirmed', '行情不足', False, None),
        ('002570', DAY+'T13:00:01+08:00', 'waiting', None, None, True, None),
        ('002570', PREV+'T13:00:01+08:00', 'rejected', None, None, True, None),
    ])['002570']
    assert [e['label'] for e in events] == ['进入观察', '形态确认', '风控受阻', '窗口已关']
    assert events[1]['at'] == events[2]['at'] == first
    terminal = DAY + 'T10:00:02+08:00'
    rows = [('002570', first, 'expired', 'waiting', '缺根', False, terminal)]
    assert te._timeline(DAY, [], rows)['002570'][0]['at'] == terminal


def test_no_intraday_interpolation_or_single_peer():
    t = datetime.fromisoformat(DAY + 'T10:00:00+08:00')
    assert te._peer_points([(t, 1)]) == {}
    assert te._peer_points([(t, 1), (t, -2), (t.replace(hour=12), 3)]) == {'10:00': -0.5}


async def test_nontrading_date_does_not_use_other_data(monkeypatch):
    monkeypatch.setattr(te, 'stored_calendar', AsyncMock(return_value=[DAY, PREV]))
    result = await te.report('000001', '2025-10-01')
    assert not result['events'] and result['benchmark'] is result['industry'] is None
