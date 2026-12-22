"""四桶成交量口径混用时的证据（不跨口径比较，但要说清是哪一桶、缺几分种）。"""
from datetime import datetime

import pytest

from app.services import dynamic_entry
from app.services.data_evidence import SH

DAY = '2026-12-17'


def bar(hm, basis, v, source='calibrated_1m', calibrated_minutes=5):
    return dict(t=f'{DAY} {hm}:00', o=10, h=10.1, l=9.9, c=10.05, v=v, quality='ok',
                volume_basis=basis, source=source, calibrated_minutes=calibrated_minutes)


def test_mixed_bases_report_which_bucket_is_off_basis():
    recent = [bar('10:25', 'native_lots', 100), bar('10:30', 'native_lots', 110),
              bar('10:35', 'native_lots', 120),
              bar('10:40', 'sampled_counter', None, 'sampled_calibrated_1m', 3)]
    volumes, evidence = dynamic_entry.window_volumes(recent, datetime(2026, 12, 17, 10, 41, tzinfo=SH))
    assert volumes is None
    # 唯一偏离桶且量缺失（校准分钟不足）：理由要说清是「缺量」而非笼统的「口径不同」。
    assert evidence['method'] == 'unavailable'
    assert evidence['reason'] == '四桶口径混用且唯一偏离桶缺量，历史同口径回补不足'
    assert evidence['bases'] == ['native_lots', 'sampled_counter']
    assert evidence['majority'] == 'native_lots'
    # 唯一偏离桶：10:40，只凑到 3 个校准分钟（不是口径冲突，是校准分钟缺口）
    assert evidence['off_basis'] == [dict(t=f'{DAY} 10:40:00', basis='sampled_counter',
                                          calibrated_minutes=3)]
    assert [b['basis'] for b in evidence['buckets']] == ['native_lots'] * 3 + ['sampled_counter']
    assert evidence['buckets'][-1]['v'] is None
    assert len(evidence['buckets']) == 4


def test_uniform_basis_still_compares_same_day_values():
    recent = [bar('10:25', 'native_lots', 100), bar('10:30', 'native_lots', 110),
              bar('10:35', 'native_lots', 120), bar('10:40', 'native_lots', 150)]
    volumes, evidence = dynamic_entry.window_volumes(recent, datetime(2026, 12, 17, 10, 41, tzinfo=SH))
    assert volumes == [100, 110, 120, 150] and evidence['method'] == 'same_day'


def test_single_off_basis_missing_bucket_recovers_via_prior_sessions(monkeypatch):
    """唯一偏离桶缺量且历史有同口径同刻量 → 回补那一桶，四桶同口径可比。"""
    recent = [bar('10:25', 'sampled_counter', 100, 'wb_market_minute'),
              bar('10:30', 'sampled_counter', 110, 'wb_market_minute'),
              bar('10:35', 'sampled_counter', 120, 'wb_market_minute'),
              bar('10:40', 'native_lots', None, 'sampled_calibrated_1m', 3)]

    def fake_fallback(bar_, now, fallback_days=None):
        assert bar_['volume_basis'] == 'sampled_counter'
        return dict(values=[95.0],
                    sources=[dict(day='2026-12-16', v=95.0, basis='sampled_counter',
                                  source_at='2026-12-16T10:40:00+08:00',
                                  observed_at='2026-12-16T10:40:00+08:00')],
                    missing_days=[], basis='sampled_counter', bucket='10:40')

    monkeypatch.setattr(dynamic_entry, 'fallback_volume', fake_fallback)
    volumes, evidence = dynamic_entry.window_volumes(
        recent, datetime(2026, 12, 17, 10, 41, tzinfo=SH), {'2026-12-16': []})
    assert volumes == [100, 110, 120, 95.0]
    assert evidence['method'] == 'recovered'
    assert evidence['recovered_bucket']['t'] == f'{DAY} 10:40:00'
    assert evidence['recovered_bucket']['basis'] == 'sampled_counter'
    assert evidence['provenance'][-1]['origin'] == 'prior_sessions_mean'
