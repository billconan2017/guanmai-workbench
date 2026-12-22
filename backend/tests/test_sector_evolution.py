"""Small dated fixtures. Deliberately no live network, no persistent writes."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import sector_evolution as se

DAYS = ['2025-09-24', '2025-09-25', '2025-09-26', '2025-09-29', '2025-09-30']
DAY = DAYS[-1]


def receipt(d, api, rows, at='16:00:00', received_on=None):
    return d, api, (received_on or d) + 'T' + at + '+08:00', json.dumps(rows)


def pools(d, industry='通信'):
    up = dict(dm='600001', mc='甲', hy=industry, zf=10, lbc=4, cje=200)
    return [
        receipt(d, se.LIMIT, [up, up]),
        receipt(d, se.BROKEN, [dict(dm='600002', mc='乙', hy=industry, zf=12, zdf=-4, cje=100)]),
        receipt(d, se.STRONG, [up, dict(dm='000003', mc='丙', hy='医药', zf=4, cje=550)]),
    ]


def read(tmp_path, rows, days=(DAY,)):
    return se._read_local(days, rows, se.SnapshotStore(tmp_path))


def test_changed_industry_uses_local_day_not_current_mapping_and_deduplicates(tmp_path):
    rows = pools(DAYS[0], '机械') + pools(DAYS[1]) + pools(DAYS[3]) + pools(DAY)
    sessions = read(tmp_path, rows, DAYS)
    result = se._result(DAY, 5, 'industry', '通信', DAYS, sessions)
    assert result['missing_days'] == [DAYS[2]]
    assert result['status'] == 'partial' and result['covered_days'] == 4
    top = result['items'][0]
    assert top['history'] == [None, 1, None, 1, 1]
    assert (top['streak'], top['appearances'], top['rank_delta']) == (2, 3, 0)
    points = result['selected']['points']
    assert [p['status'] for p in points] == ['not_listed', 'ready', 'missing', 'ready', 'ready']
    assert points[3]['rank_delta'] is None and not points[3]['signals']
    point = points[-1]
    assert point['count'] == 2 and point['turnover'] == 300
    assert point['change_pct'] == 3 and point['up_pct'] == 50
    assert point['limit_up'] == point['broken'] == 1
    assert point['ladder'] == [0, 0, 0, 1] and point['height'] == 4
    assert [r['code'] for r in point['leaders']] == ['600001', '600002']
    assert point['net_inflow'] is None and point['flow_at'] is None
    old = se._result(DAY, 5, 'industry', '机械', DAYS, sessions)['selected']
    assert old['points'][0]['count'] == 2 and old['points'][-1]['count'] is None


def test_concept_requires_same_day_stock_tag_and_does_not_merge_by_label(tmp_path):
    prev = DAYS[-2]
    tags = [dict(code='chgn_01', name='A股-热门概念-云计算'), dict(code='BK01', name='云计算')]
    rows = pools(prev) + pools(DAY) + [
        receipt(prev, se.TAG+'600001', tags, received_on=DAY),
        receipt(DAY, se.TAG+'600001', tags * 2),
        receipt(DAY, se.TAG+'000003', [dict(code='BK01', name='云计算')]),
        receipt(DAY, se.TAG+'600002', [dict(tags[0], date=prev)]),
    ]
    days = [prev, DAY]
    sessions = read(tmp_path, rows, days)
    report = se._result(DAY, 5, 'concept', '云计算', days, sessions)
    assert report['missing_days'] == [prev] and len(report['items']) == 1
    assert report['selected']['key'] == 'chgn_01'
    assert report['selected']['points'][-1]['turnover'] == 200
    assert report['coverage'][-1] == dict(day=DAY, sample_size=1, pool_size=3, board_count=1, mapped_boards=1)
    assert se._result(DAY, 5, 'concept', 'BK01', days, sessions)['selected'] is None


def test_auction_rejects_later_list_and_requires_exact_dated_members(tmp_path):
    opening = [dict(date=DAY, bkCode='880400', bkName='通信', jjzf='-1.23'),
               dict(date=DAY, bkCode='880402', bkName='电力', jjzf='0.23')]
    rows = pools(DAY) + [receipt(DAY, se.AUCTION, opening, '09:26:01'),
                          receipt(DAY, se.AUCTION, [dict(opening[0], jjzf=99)], '15:01:00')]
    sources, times, stocks, _ = read(tmp_path, rows)[DAY]
    board = dict(items=[dict(code='600002'), dict(code='600002')], day=DAY,
                 complete=True, received_at=DAY+'T19:00:00+08:00')
    for archive in ({}, {'880400': dict(board, day=DAYS[0])}, {'880400': dict(board, complete=False)}):
        data = se._frame(DAY, 'auction', (sources, times, stocks, archive))['880400']
        assert data['status'] == 'partial' and data['rank'] == 2 and data['change_pct'] == -1.23
        assert data['count'] is None and data['limit_up'] is None and data['leaders'] == []
    data = se._frame(DAY, 'auction', (sources, times, stocks, {'880400': board}))['880400']
    assert data['status'] == 'ready' and data['count'] == 1 and data['broken'] == 1
    assert data['membership_at'] == board['received_at'] and data['received_at'].endswith('09:26:01+08:00')


def test_missing_pool_never_turns_into_zero(tmp_path):
    no_broken = read(tmp_path, [r for r in pools(DAY) if r[1] != se.BROKEN])
    frame = se._frame(DAY, 'industry', no_broken[DAY])
    assert frame['通信']['broken'] is None and frame['通信']['status'] == 'partial'
    no_limit = read(tmp_path, [r for r in pools(DAY) if r[1] != se.LIMIT])
    assert se._frame(DAY, 'industry', no_limit[DAY]) == {}


def test_same_snapshot_flow_no_duplicates_no_lookahead_or_cross_time_divergence(tmp_path):
    def row(code, amount, when=DAY+'10:18:19'):
        return dict(dm=code, mc='样本', zljlr=amount, zdf=-1, t=when)
    rows = [row('600001', -10)] * 2 + [row('600002', -5),
            row('600001', 999, DAY+'16:30:00'), row('600002', 1000, DAYS[0]+'16:30:00')]
    session = read(tmp_path, pools(DAY))[DAY]
    stocks = session[2]
    snap = SimpleNamespace(sources={se.CAPITAL_AMOUNT: (rows, DAY+'T15:35:00+08:00')})
    for code, flow in se._flows(snap, DAY, stocks).items():
        stocks[code].update(flow)
    p = se._point(DAY, se._frame(DAY, 'industry', session), '通信', None)
    assert p['net_inflow'] == -15 and p['flow_count'] == 2
    assert p['flow_at'] == DAY+'T10:18:19+08:00' and p['flow_received_at'] == DAY+'T15:35:00+08:00'
    assert p['flow_change_pct'] == -1 and p['change_pct'] == 3 and not p['signals']
    rows.append(row('600002', 500))
    assert list(se._flows(snap, DAY, stocks)) == ['600001']


def test_cap_six_leaders_keeps_turnover_leader_and_new_rank(tmp_path):
    rows = pools(DAY)
    strong = [dict(dm=f'6001{i:02}', mc='样本', hy='医药', zf=7-i, cje=1000+i) for i in range(9)]
    session = read(tmp_path, rows[:2] + [receipt(DAY, se.STRONG, strong)])[DAY]
    p = se._point(DAY, se._frame(DAY, 'industry', session), '医药', dict(rank=5, broken=0))
    assert p['rank_delta'] == 3 and p['signals'] == ['名次上升 3 位']
    assert len(p['leaders']) == 6 and p['leaders'][-1]['code'] == '600108'


@pytest.mark.parametrize('window', [5, 10, 20])
async def test_report_uses_trade_calendar_no_weekend_no_future_no_substitute(monkeypatch, tmp_path, window):
    days = [f'2025-09-{d:02}' for d in range(1, 31) if se.date(2025, 9, d).weekday() < 5][-window:]
    monkeypatch.setattr(se, 'stored_calendar', AsyncMock(return_value=days+['2025-10-09']))
    data = read(tmp_path, [row for d in days for row in pools(d)], days)
    load = AsyncMock(return_value=data)
    monkeypatch.setattr(se, '_sessions', load)
    report = await se.report(DAY, window)
    assert report['days'] == days and report['covered_days'] == window and report['status'] == 'ready'
    assert report['items'][0]['streak'] == window
    for day in ('2025-10-01', '2025-10-04'):
        closed = await se.report(day, window)
        assert not closed['items'] and closed['status'] == 'missing' and closed['gaps']
    load.assert_awaited_once_with(tuple(days))
