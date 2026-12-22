"""v9 A段派生层：桶归属右标签、partial/degraded、幂等、竞价缺口口径标签。

全部用临时 warehouse（monkeypatch WAREHOUSE/DERIVED），绝不触碰生产派生层。
桶口径基准来自原生 5m/60m 逐 bar 对照（2026-12-17，480 bar）：
桶归属 (B, B+n]，ts=桶起点；旧版 floor 分桶产生 50 桶已证伪。
"""
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.services import derive

DAY = '2026-12-17'

_TEXT = ('code', 'date', 'time', 'frequency', 'source')
_NUMBERS = ('open', 'high', 'low', 'close', 'previous_close', 'volume_lots',
            'amount_yuan', 'cumulative_amount_yuan', 'cumulative_volume_lots', 'avg_price')
_SCHEMA = pa.schema([(k, pa.string()) for k in _TEXT] + [(k, pa.float64()) for k in _NUMBERS])


def _row(code, hm, *, o=10.0, h=10.5, l=9.9, c=10.2, v=100.0, a=1000.0, freq='1m'):
    return dict(code=code, date=DAY, time=f'{DAY} {hm}:00', frequency=freq,
                source='kline_vip_history', open=o, high=h, low=l, close=c,
                previous_close=None, volume_lots=v, amount_yuan=a,
                cumulative_amount_yuan=None, cumulative_volume_lots=None, avg_price=None)


def _write(root, code, rows, freq='1m'):
    p = root / f'date={DAY}' / f'{code}-{freq}.parquet'
    p.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=_SCHEMA), p)


@pytest.fixture()
def wh(tmp_path, monkeypatch):
    root = tmp_path / 'chart_bars'
    monkeypatch.setattr(derive, 'WAREHOUSE', root)
    monkeypatch.setattr(derive, 'DERIVED', tmp_path / 'derived')
    return root


def _minutes(times, code='000001'):
    """每分钟不同价，便于验证 first/max/min/last 取值。"""
    return [_row(code, hm, o=10.0 + i * 0.01, h=10.5 + i * 0.01,
                 l=9.9 + i * 0.01, c=10.2 + i * 0.01, v=100.0 + i, a=1000.0 + i)
            for i, hm in enumerate(times)]


def test_bucket_boundaries_right_label_includes_right_endpoint(wh):
    """09:31..09:35→09:30 桶；11:26..11:30→11:25；13:01..13:05→13:00；14:56..15:00→14:55。"""
    times = ['09:31', '09:32', '09:33', '09:34', '09:35',
             '11:26', '11:27', '11:28', '11:29', '11:30',
             '13:01', '13:02', '13:03', '13:04', '13:05',
             '14:56', '14:57', '14:58', '14:59', '15:00']
    _write(wh, '000001', _minutes(times))
    s = derive.rebuild_day(DAY, ('5m',))
    assert s['periods']['5m']['rows'] == 4
    bars = derive.read_bars(DAY, '5m', '000001')
    assert [b['ts'][11:16] for b in bars] == ['09:30', '11:25', '13:00', '14:55']
    assert all(b['bars'] == 5 and not b['partial'] for b in bars)
    first = bars[0]
    assert first['open'] == 10.0                      # first(open)
    assert first['high'] == pytest.approx(10.54)      # max(high) i=4
    assert first['low'] == pytest.approx(9.9)         # min(low) i=0
    assert first['close'] == pytest.approx(10.24)     # last(close)
    assert first['volume'] == pytest.approx(sum(100.0 + i for i in range(5)))
    assert first['amount'] == pytest.approx(sum(1000.0 + i for i in range(5)))


def test_auction_minute_clamped_into_first_bucket(wh):
    """09:30 竞价分钟（若源里有）归首桶，不另起一桶。"""
    _write(wh, '000001', _minutes(['09:30', '09:31', '09:32', '09:33', '09:34', '09:35']))
    derive.rebuild_day(DAY, ('5m',))
    bars = derive.read_bars(DAY, '5m', '000001')
    assert len(bars) == 1 and bars[0]['ts'][11:16] == '09:30'
    assert bars[0]['bars'] == 6  # 竞价 + 5 连续分钟


def test_full_day_48_buckets_no_false_partial(wh):
    """全交易日 240 根（无 09:30）→ 5m 48 桶、15m 16、30m 8、60m 4，partial 全 0。"""
    from app.market_hours import time_grid
    times = [t for t in time_grid(1) if t != '09:30']
    assert len(times) == 240
    _write(wh, '000001', _minutes(times))
    s = derive.rebuild_day(DAY, ('5m', '15m', '30m', '60m'))
    counts = {p: v['rows'] for p, v in s['periods'].items()}
    assert counts == {'5m': 48, '15m': 16, '30m': 8, '60m': 4}
    assert all(v['partial'] == 0 and v['degraded'] == 0 for v in s['periods'].values())
    b60 = derive.read_bars(DAY, '60m', '000001')
    assert [b['ts'][11:16] for b in b60] == ['09:30', '10:30', '13:00', '14:00']
    assert [b['bars'] for b in b60] == [60, 60, 60, 60]


def test_partial_when_bucket_missing_rows(wh):
    _write(wh, '000001', _minutes(['09:31', '09:32', '09:35']))  # 首桶只有 3/5 根
    s = derive.rebuild_day(DAY, ('5m',))
    bars = derive.read_bars(DAY, '5m', '000001')
    assert bars[0]['partial'] is True and bars[0]['bars'] == 3
    assert s['periods']['5m']['partial'] == 1


def test_degraded_when_ok_minutes_below_half(wh):
    _write(wh, '000001', _minutes([f'09:{m:02d}' for m in range(31, 41)]))  # 10 根 << 120.5
    s = derive.rebuild_day(DAY, ('5m',))
    assert s['periods']['5m']['degraded'] == 2
    assert all(b['degraded'] for b in derive.read_bars(DAY, '5m', '000001'))


def test_pg_ok_counts_rescue_degraded(wh):
    """parquet 只有 10 根但 PG 当日 ok=240 → 不判 degraded（同源门槛取大）。"""
    _write(wh, '000001', _minutes([f'09:{m:02d}' for m in range(31, 41)]))
    import duckdb
    con = duckdb.connect()
    try:
        t = derive._rebuild_intraday(con, str(wh / f'date={DAY}' / '*-1m.parquet'),
                                     DAY, '5m', {'000001': 240})
    finally:
        con.close()
    assert not any(t.column('degraded').to_pylist())


def test_idempotent_and_fingerprint_skip(wh):
    _write(wh, '000001', _minutes(['09:31', '09:32', '09:33', '09:34', '09:35']))
    derive.rebuild_day(DAY, ('5m',))
    p = derive.DERIVED / 'kline' / '5m' / f'date={DAY}' / 'part.parquet'
    b1 = p.read_bytes()
    s2 = derive.rebuild_day(DAY, ('5m',))
    assert s2['periods']['5m']['skipped'] is True
    assert p.read_bytes() == b1
    s3 = derive.rebuild_day(DAY, ('5m',), force=True)
    assert s3['periods']['5m']['skipped'] is False
    # 同参数重跑：排序键固定 (symbol,ts)，内容逐 bar 一致
    assert derive.read_bars(DAY, '5m') == derive.read_bars(DAY, '5m')


def test_auction_coverage_per_symbol_not_global_bool(wh):
    """一只有竞价、一只没有 → 覆盖率 50%，缺失清单点名，不造数。"""
    _write(wh, '000001', _minutes(['09:30', '09:31', '09:32', '09:33', '09:34', '09:35']))
    _write(wh, '000002', _minutes(['09:31', '09:32', '09:33', '09:34', '09:35'], code='000002'))
    s = derive.rebuild_day(DAY, ('5m',))
    cov = s['periods']['5m']['auction_coverage']
    assert cov['symbols_total'] == 2
    assert cov['symbols_with_auction'] == 1
    assert cov['symbols_missing_auction'] == 1
    assert cov['coverage_pct'] == 50.0
    assert cov['missing_sample'] == ['000002']
    assert s['periods']['5m']['bucket_label'] == 'start'
    # 缺竞价的股首桶量额确实更小（如实，不补造）
    bars = {b['symbol']: b for b in derive.read_bars(DAY, '5m') if b['ts'][11:16] == '09:30'}
    assert bars['000001']['volume'] > bars['000002']['volume']


def test_null_amount_minute_not_invented(wh):
    """桶内某分钟 amount=None → sum 少算该分钟，不填零不造数（000608 11:16 实证）。"""
    rows = _minutes(['11:16', '11:17', '11:18', '11:19', '11:20'], code='000608')
    rows[0]['amount_yuan'] = None
    rows[0]['volume_lots'] = None
    _write(wh, '000608', rows)
    derive.rebuild_day(DAY, ('5m',))
    b = derive.read_bars(DAY, '5m', '000608')[0]
    assert b['ts'][11:16] == '11:15'
    assert b['amount'] == pytest.approx(sum(1000.0 + i for i in range(1, 5)))
    assert b['volume'] == pytest.approx(sum(100.0 + i for i in range(1, 5)))
    assert b['bars'] == 5  # 行仍在，只是量额缺失
    from app.services.derived_delivery import _read
    visible = _read('000608',DAY,'5m',1)['items'][0]
    assert visible['v'] is None and visible['a'] is None and visible['incomplete_totals']


def test_read_bars_missing_partition_returns_none(wh):
    assert derive.read_bars('2020-01-01', '5m') is None


def test_rebuild_range_continues_after_failure(wh):
    _write(wh, '000001', _minutes(['09:31', '09:32', '09:33', '09:34', '09:35']))
    (wh / 'date=2026-12-18').mkdir(parents=True)  # 空分区 → 无 1m 文件，rebuild 失败
    r = derive.rebuild_range('2026-12-17', '2026-12-18', ('5m',))
    assert r['days_total'] == 2 and r['ok'] == 1
    assert [f['day'] for f in r['failed']] == ['2026-12-18']
    assert r['rows_by_day'][DAY]['5m'] == 1


def test_finalize_day_writes_breadth_with_day_key(wh, monkeypatch):
    """finalize_day 落 breadth JSON 必带 day（曾漏，已修）；复用传入 mood 不重算。"""
    _write(wh, '000001', _minutes(['09:31', '09:32', '09:33', '09:34', '09:35']))
    ev = {'market_snapshot_all': {'status': 'ready', 'payload': [
        {'dm': '000001', 't': DAY, 'pc': 1.5, 'p': 10.2},
        {'dm': '000002', 't': DAY, 'pc': -0.5, 'p': 9.8},
        {'dm': '000003', 't': DAY, 'pc': 0.0, 'p': 10.0},
    ]}}
    mood = {'up': 1, 'down': 1}
    fin = derive.finalize_day(DAY, ev, mood)
    assert fin['breadth']['day'] == DAY
    assert fin['breadth']['up'] == 1 and fin['breadth']['down'] == 1 and fin['breadth']['flat'] == 1
    saved = json.loads((derive.DERIVED / 'breadth' / f'{DAY}.json').read_text())
    assert saved['day'] == DAY and saved['pool_total'] == 3
    snap = json.loads((derive.DERIVED / 'market_snapshot' / f'{DAY}.json').read_text())
    assert snap['mood'] == mood  # 复用，不重算
    assert derive.read_json('breadth', DAY)['day'] == DAY
    assert derive.read_json('breadth', '2020-01-01') is None

def test_review_does_not_overwrite_real_breadth_with_missing_receipt(wh):
    _write(wh, '000001', _minutes(['09:31']))
    derive.rebuild_day(DAY, ('5m',))
    good = {'market_snapshot_all':dict(status='ready',fetched_at=DAY+'T07:02:00Z',
            payload=[dict(dm='000001',t=DAY,p=10.0,pc=2.0)])}
    derive.write_day_jsons(DAY, good, {'sample':1})
    assert derive.write_day_jsons(DAY, {}, {})['retained']
    snap = derive.read_json('market_snapshot',DAY)
    assert snap['derive']['5m']['rows']==1
    assert snap['as_of']==DAY+'T15:02:00+08:00'
    assert snap['mood']['sample']==1
    assert derive.read_json('breadth',DAY)['pool_total']==1


def test_no_invented_minutes_when_only_native_5m_exists(wh):
    rows=[_row('000001', t, freq='5m') for t in ['09:35','09:40','09:45']]
    _write(wh,'000001',rows,'5m')
    s=derive.rebuild_day(DAY, ('5m','15m'))
    assert s['periods']['5m']['verified_symbols']==0
    assert s['periods']['15m']['native_5m_only']==1
    result=derive.read_bars(DAY,'15m')[0]
    assert result['degraded'] and not result['partial'] and result['bars']==3
    assert result['volume']==300
    assert derive.read_bars(DAY,'15m',"000001' or true --")==[]


def test_opening_auction_never_conceals_missing_continuous_bar(wh):
    _write(wh,'000001',_minutes(['09:30','09:31','09:32','09:33','09:35']))
    derive.rebuild_day(DAY, ('5m',))
    assert derive.read_bars(DAY,'5m')[0]['partial'] is True
