"""集合竞价分时（auction_curve）与分时叠加线（chart_overlay）的口径测试。

竞价逐笔的实测结论（2026-12-15 600171，market_tick_history）：
- 09:15:02–09:24:59 每 3 秒一条（p 虚拟撮合价、v 源字段）；09:25:02 为开盘撮合结果；
- ts 是成交方向（0/1/2），v 是单笔量（股）不是累计量 —— 本模块原样保留 v、不换算。

板块叠加线没有官方板块指数分钟线，本地按行业成分逐分钟 pct 中位数聚合，
每分钟至少 2 只有效报价才出点（与个股分时「同业样本」同口径）。
"""
from datetime import datetime

from app.services import auction_curve as ac
from app.services.chart_overlay import MIN_MEMBERS, _sector_points


def tick(t, p, v=None, ts=0):
    return {'d': '2026-12-15', 't': t, 'p': p, 'v': v, 'ts': ts}


def test_auction_points_take_last_tick_of_each_minute_up_to_0930():
    rows = [
        tick('09:15:02', 23.48, 31600),
        tick('09:15:05', 23.46, 31600),
        tick('09:15:11', 23.50, 32500),
        tick('09:16:30', 23.40, 40000),
        tick('09:24:59', 22.75, 400600),
        tick('09:25:02', 22.96, 446800, ts=1),   # 开盘撮合
        tick('09:30:02', 22.95, 336100, ts=2),   # 连续竞价，不属于竞价段
        tick('14:59:59', 25.54, 200, ts=2),
    ]
    points = ac.points(rows)
    assert [p['hm'] for p in points] == ['09:15', '09:16', '09:24', '09:25']
    assert points[0]['price'] == 23.50 and points[0]['at'] == '09:15:11'
    # v 原样保留，不做单位换算，也不做差分（量脉 v 是单笔量）
    assert points[0]['v'] == 32500
    assert points[-1]['price'] == 22.96


def test_auction_points_skip_unparsable_and_never_interpolate():
    rows = [
        tick('09:15:02', None, 10),
        tick('09:15:05', 0, 10),
        tick('09:17:01', 23.2, 100),
        {'t': '', 'p': 23.0},
        {'t': '09:18', 'p': 23.1, 'v': 5},          # HH:MM 也能归一成 HH:MM:00
    ]
    points = ac.points(rows)
    assert [p['hm'] for p in points] == ['09:17', '09:18']
    assert points[1]['at'] == '09:18:00'


def test_auction_points_empty_when_no_auction_ticks():
    assert ac.points([]) == []
    assert ac.points([tick('09:30:00', 10.0), tick('10:00:00', 10.1)]) == []


def rows_of(*items):
    return [item for item in items]


def test_sector_overlay_points_need_two_members_per_minute():
    t1 = datetime.fromisoformat('2026-12-15T09:31:00+08:00')
    t2 = datetime.fromisoformat('2026-12-15T09:32:00+08:00')
    rows = rows_of((t1, 1.0), (t1, 3.0), (t1, 5.0), (t1, None),
                   (t2, 2.0), (t2, None))
    points = _sector_points(rows)
    assert points == {'09:31': 3.0}          # 09:32 只有 1 只有效 → 不出点
    assert MIN_MEMBERS == 2


def test_sector_overlay_points_sort_by_minute_and_ignore_missing_pct():
    t1 = datetime.fromisoformat('2026-12-15T14:59:00+08:00')
    t2 = datetime.fromisoformat('2026-12-15T09:35:00+08:00')
    points = _sector_points([(t1, -1.25), (t1, -1.75), (t2, 0.5), (t2, 0.7), (t2, 0.9)])
    assert list(points) == ['09:35', '14:59']
    assert points['09:35'] == 0.7 and points['14:59'] == -1.5
