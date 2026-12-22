"""收盘定格回放：只认主源、同日、源时间不早于 15:00 的归档收件，且不改写历史。"""
from app.services.snapshot_recovery import closing_candidate, packet_stamp


def test_packet_stamp_requires_every_row_on_the_same_day():
    day = '2026-12-15'
    assert packet_stamp([{'t': day + ' 15:35:22'}], day).isoformat() == '2026-12-15T15:35:22+08:00'
    assert packet_stamp([{'t': day + ' 15:35:22'}, {'t': '2026-12-14 15:35:22'}], day) is None
    assert packet_stamp([], day) is None
    assert packet_stamp(None, day) is None


def test_closing_candidate_picks_newest_primary_packet_and_ignores_failover():
    day = '2026-12-15'
    history = [
        {'id': 1, 'fetched_at': 'x', 'payload': {'sourceApi': 'market_snapshot_all',
         'source_packet': [{'t': day + ' 15:30:15'}, {'t': day + ' 15:30:15'}]}},
        {'id': 2, 'fetched_at': 'x', 'payload': {'sourceApi': 'market_quote_all',
         'source_packet': [{'t': day + ' 15:34:56'}]}},
        {'id': 3, 'fetched_at': 'x', 'payload': {'sourceApi': 'market_snapshot_all',
         'source_packet': [{'t': day + ' 15:35:22'}]}},
        {'id': 4, 'fetched_at': 'x', 'payload': {'sourceApi': 'market_snapshot_all',
         'source_packet': [{'t': day + ' 15:35:22'}]}},
    ]
    best = closing_candidate(history, day)
    assert best['receipt_id'] == 3 and best['stamp'] == '2026-12-15T15:35:22+08:00'
    # 上午/盘中收件（早于 15:00）不算收盘定格
    early = [{'id': 9, 'fetched_at': 'x', 'payload': {'sourceApi': 'market_snapshot_all',
              'source_packet': [{'t': day + ' 14:57:46'}]}}]
    assert closing_candidate(early, day) is None
    assert closing_candidate([], day) is None


def test_recovered_closing_tape_makes_session_quote_ready_and_lists_suspended():
    from datetime import datetime
    from app.services.data_evidence import SH
    from app.services.readiness import assess
    day = '2026-12-15'
    base = {'p': 10, 'o': 9.5, 'yc': 9.4, 'cje': 1e8, 'v': 100, 't': day + ' 15:35:22'}
    suspended = {'p': 0, 'o': 0, 'yc': 9.9, 'cje': 0, 'v': 0, 't': day + ' 15:35:22'}
    ev = {'basic_stock_list': {'status': 'ready', 'payload': [{'dm': '000001'}, {'dm': '600180'}]},
          'market_snapshot_all': {'status': 'ready',
                                  'payload': [{**base, 'dm': '000001'}, {**suspended, 'dm': '600180'}]}}
    item = next(i for i in assess(day, ev, datetime(2026, 12, 15, 16, tzinfo=SH))['items']
                if i['key'] == 'quote')
    assert item['status'] == 'ready' and item['value'] == '1/1条关键字段齐全'
    assert '无成交（停牌/未上市）1 只不计入' in item['detail']
    assert '逐条时效通过 1/1' in item['detail']
