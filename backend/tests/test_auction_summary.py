"""v9 I段：竞价统计同源接线（auction_summary → breadth.from_rows）。

纯函数测试，不连 PG、不打上游。验证：
- 家数走 breadth 唯一口径（停牌/无涨幅剔除、平盘单列、含北交所）
- count（归档行数）与 pool_total（过滤后池）语义分离
- day 缺省从 uptime 推导；as_of 取排序后最后 uptime（北京时间 ISO）
- 新 summary 必带 breadth_caliber 标记。行业分布用统一分类服务，不能复用旧行业1分桶。
"""
from app.services import breadth
from app.youzi.service import auction_summary

DAY = '2026-12-18'
UP = '2026-12-18 09:25:30'


def row(code, pct, price=10.0, uptime=UP, **kw):
    return {'code': code, 'name': kw.pop('name', code), 'pct': pct, 'price': price,
            'uptime': uptime, 'amount': kw.pop('amount', 1e6),
            'industry1': kw.pop('industry1', '电子'), 'industry2': '', **kw}


def test_up_down_flat_same_caliber_as_breadth():
    rows = [row('000001', 1.5), row('000002', -0.5), row('600519', 0.0), row('920097', 12.0)]
    s = auction_summary(rows, DAY)
    b = breadth.from_rows(rows, DAY)
    assert (s['up'], s['down'], s['flat']) == (b['up'], b['down'], b['flat']) == (2, 1, 1)
    assert s['pool_total'] == 4  # 北交所 920097 计入


def test_suspended_and_no_pct_excluded_from_counts():
    rows = [row('000001', 1.0), row('000002', 1.0, price=0.0), row('000003', None)]
    s = auction_summary(rows, DAY)
    assert s['count'] == 3  # 归档行数保留原义
    assert s['pool_total'] == 1 and s['up'] == 1
    assert s['breadth_exclusions']['no_price'] == 1
    assert s['breadth_exclusions']['no_pct'] == 1


def test_count_vs_pool_total_semantics():
    """count=len(rows) 与 pool_total（过滤+去重后）不互相覆盖。"""
    rows = [row('000001', 1.0), row('000001', 2.0), row('000002', -1.0, price=0.0)]
    s = auction_summary(rows, DAY)
    assert s['count'] == 3 and s['pool_total'] == 1


def test_day_inferred_from_uptime():
    rows = [row('000001', 1.0, uptime='2026-12-17 09:25:30')]
    s = auction_summary(rows)  # 不传 day
    assert s['pool_total'] == 1 and s['up'] == 1
    assert s['as_of'].startswith('2026-12-17T09:25:30')


def test_as_of_is_last_uptime_beijing_iso():
    rows = [row('000001', 1.0, uptime='2026-12-18 09:25:29'),
            row('000002', 1.0, uptime=UP)]
    s = auction_summary(rows, DAY)
    assert s['as_of'] == '2026-12-18T09:25:30+08:00'
    assert s['uptime'] == UP


def test_empty_rows_missing_not_zero():
    s = auction_summary([], DAY)
    assert s['count'] == 0 and s['pool_total'] == 0
    assert s['up'] is None and s['down'] is None and s['flat'] is None
    assert s['median_pct'] is None and s['amount_total'] is None
    assert s['as_of'] is None


def test_strong_weak_thresholds():
    rows = [row('000001', 9.8), row('000002', 10.5), row('000003', -9.8),
            row('000004', -12.0), row('000005', 9.79)]
    s = auction_summary(rows, DAY)
    assert s['strong'] == 2 and s['weak'] == 2


def test_industries_bucket_and_unclassified(monkeypatch, tmp_path):
    monkeypatch.setenv('GUANMAI_CLASSIFY_ROOT',str(tmp_path))
    rows = [row('000001', 2.0, industry1='旧口径', industry2='电子'),
            row('000002', -1.0, industry1='旧口径', industry2='电子'),
            row('920097', 12.0, industry1='旧口径')]
    s = auction_summary(rows, DAY)
    names = {i['name']: i for i in s['industries']}
    assert names['电子']['count'] == 2 and names['电子']['up'] == 1
    assert names['未分类']['count'] == 1
    assert '旧口径' not in names and names['电子']['source_counts'] == {'youzi':2}
    # 按中位涨幅降序：未分类(12.0) 在 电子(0.5) 前
    assert s['industries'][0]['name'] == '未分类'


def test_new_summary_carries_caliber_marker():
    """保留同源家数标记，行业分布另按本地已核分类重算。"""
    s = auction_summary([row('000001', 1.0)], DAY)
    assert s['breadth_caliber'] and 'breadth.py' in s['breadth_caliber']


def test_from_rows_maps_fields_and_defaults_day():
    rows = [{'code': '000001', 'pct': 1.0, 'price': 5.0}]  # 无 t 字段
    b = breadth.from_rows(rows, DAY, as_of=UP)
    assert b['pool_total'] == 1 and b['up'] == 1
    assert b['as_of'] == '2026-12-18T09:25:30+08:00'


def test_from_rows_ignores_non_dict_and_keeps_own_t():
    rows = [{'code': '000001', 'pct': 1.0, 'price': 5.0, 't': '2026-12-17 15:00:00'},
            'garbage', None, {'code': '000002', 'pct': 1.0, 'price': 5.0}]
    b = breadth.from_rows(rows, DAY)
    # 自带旧 t 的行按旧时间剔除；无 t 的行以 day 作标签保留
    assert b['pool_total'] == 1
    assert b['exclusions']['stale_time'] == 1
