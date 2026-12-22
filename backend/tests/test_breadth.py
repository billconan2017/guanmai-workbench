"""v9 I段 breadth：全站唯一权威涨跌家数口径（纯函数，≥8 例边界）。

口径决议（〇段基线物证支持）：全市场含北交所、剔停牌(价格<=0)/旧时间/无涨幅/
身份表外；pct>0 涨、<0 跌、==0 平盘单列；涨跌停池缺失保留 None 不填零。
"""
from datetime import datetime, timezone

from app.services import breadth

DAY = '2026-12-18'


def q(code, pct, p=10.0, t=DAY, **kw):
    return {'dm': code, 't': t, 'pc': pct, 'p': p, **kw}


def test_up_down_flat_split():
    rows = [q('000001', 1.5), q('000002', -0.5), q('000003', 0.0), q('600519', 2.0)]
    b = breadth.compute(rows, DAY)
    assert (b['up'], b['down'], b['flat'], b['pool_total']) == (2, 1, 1, 4)
    assert b['day'] == DAY
    assert b['pct_up'] == 50.0
    assert 'caliber' in b


def test_zero_pct_is_flat_not_up():
    """边界 0%：平盘单列，不并入涨跌（>=0 判涨是错的）。"""
    b = breadth.compute([q('000001', 0.0), q('000002', 0.0)], DAY)
    assert (b['up'], b['down'], b['flat']) == (0, 0, 2)


def test_suspended_no_price_excluded():
    rows = [q('000001', 1.0, p=0.0), q('000002', -1.0, p=None), q('000003', 1.0)]
    b = breadth.compute(rows, DAY)
    assert b['pool_total'] == 1 and b['up'] == 1
    assert b['exclusions']['no_price'] == 2


def test_stale_time_excluded():
    rows = [q('000001', 1.0, t='2026-12-17'), q('000002', 1.0, t=None), q('000003', 1.0)]
    b = breadth.compute(rows, DAY)
    assert b['pool_total'] == 1
    assert b['exclusions']['stale_time'] == 2


def test_missing_pct_excluded_not_counted_flat():
    rows = [q('000001', None), q('000002', 'nan'), q('000003', 0.0)]
    b = breadth.compute(rows, DAY)
    assert b['exclusions']['no_pct'] == 2
    assert (b['up'], b['down'], b['flat']) == (0, 0, 1)


def test_beijing_exchange_included():
    """北交所 92/43/83/87/88 前缀全部入池。"""
    rows = [q('920097', 12.0), q('430047', 1.0), q('830799', -1.0),
            q('870199', 0.0), q('880001', 0.5)]
    b = breadth.compute(rows, DAY)
    assert b['pool_total'] == 5
    assert (b['up'], b['down'], b['flat']) == (3, 1, 1)
    assert b['exclusions']['bad_code'] == 0


def test_new_stock_301_included():
    b = breadth.compute([q('301639', 5.0), q('688981', -2.0)], DAY)
    assert b['pool_total'] == 2 and b['up'] == 1 and b['down'] == 1


def test_all_flat():
    rows = [q(f'00000{i}', 0.0) for i in range(1, 6)]
    b = breadth.compute(rows, DAY)
    assert (b['up'], b['down'], b['flat']) == (0, 0, 5)
    assert b['pct_up'] == 0.0


def test_empty_pool_returns_none_not_zero():
    """空池：家数 None（缺数不冒充 0），pool_total=0。"""
    b = breadth.compute([], DAY)
    assert b['up'] is None and b['down'] is None and b['flat'] is None
    assert b['pct_up'] is None and b['pool_total'] == 0


def test_identities_filter():
    rows = [q('000001', 1.0), q('000002', 1.0)]
    b = breadth.compute(rows, DAY, identities={'000001'})
    assert b['pool_total'] == 1
    assert b['exclusions']['not_listed'] == 1


def test_bad_code_excluded():
    # snapshot_records 先按 \d{6} 过滤（12345/ABCDEF 直接丢弃，不进 exclusions）；
    # 六位但非 A 股前缀（200001 B股）在 breadth 里记 bad_code。
    rows = [q('12345', 1.0), q('ABCDEF', 1.0), q('200001', 1.0), q('000001', 1.0)]
    b = breadth.compute(rows, DAY)
    assert b['exclusions']['bad_code'] == 1
    assert b['pool_total'] == 1


def test_limit_pools_missing_stay_none():
    b = breadth.compute([q('000001', 1.0)], DAY)
    assert b['limit_up'] is None and b['limit_down'] is None
    b2 = breadth.compute([q('000001', 1.0)], DAY, limit_up=50, limit_down=7)
    assert (b2['limit_up'], b2['limit_down']) == (50, 7)


def test_duplicate_code_deduped():
    rows = [q('000001', 1.0), q('000001', -1.0)]
    b = breadth.compute(rows, DAY)
    assert b['pool_total'] == 1  # 同码后值覆盖，不双计


def test_from_evidence_as_of_isoformat_and_pools():
    fetched = datetime(2026, 12, 18, 14, 2, 2, tzinfo=timezone.utc)
    ev = {
        'market_snapshot_all': {'status': 'ready', 'fetched_at': fetched,
                                'payload': [q('000001', 1.0), q('000002', -1.0), q('000003', 0.0)]},
        'basic_stock_list': {'status': 'ready', 'payload': [
            {'dm': '000001'}, {'dm': '000002'}, {'dm': '000003'}]},
        'stockpool_limit_up': {'status': 'ready', 'payload': [{'dm': '000001'}]},
        'stockpool_limit_down': {'status': 'missing', 'payload': None},
    }
    b = breadth.from_evidence(ev, DAY)
    # as_of 归一为北京时间 ISO 串：UTC 14:02:02 → +08:00 22:02:02
    assert isinstance(b['as_of'], str) and b['as_of'].startswith('2026-12-18T22:02:02')
    assert b['as_of'].endswith('+08:00')
    assert b['day'] == DAY
    assert (b['up'], b['down'], b['flat']) == (1, 1, 1)
    assert b['limit_up'] == 1 and b['limit_down'] is None


def test_from_evidence_missing_snapshot():
    b = breadth.from_evidence({}, DAY)
    assert b['pool_total'] == 0 and b['up'] is None