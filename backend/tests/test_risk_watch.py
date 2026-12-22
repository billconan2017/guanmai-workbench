"""风险与两融：解禁限售 / 大股东减持 / 融资融券明细的归一化与发布时钟。"""
from datetime import datetime

import pytest

from app.services import risk_watch as rw
from app.services.data_evidence import SH


def test_unlock_rows_keep_window_date_and_units():
    rows = rw.normalize('trade_unlock', [
        {'dm': '001369', 'mc': '双欣材料', 'rdate': '2026-12-30', 'ramount': 40551.96,
         'rprice': 38.4433, 'batch': 3, 'pdate': '2025-12-29'},
        {'dm': '001396.SZ', 'mc': '誉帆科技', 'rdate': '2026-12-30', 'ramount': 918.5,
         'rprice': 2.243, 'batch': 3, 'pdate': '2025-12-29'},
    ])
    assert [r['code'] for r in rows] == ['001369', '001396']
    assert rows[0]['unlock_date'] == '2026-12-30' and rows[0]['notice_date'] == '2025-12-29'
    assert rows[0]['shares_10k'] == 40551.96 and rows[0]['value_100m'] == 38.4433


def test_reduction_rows_carry_type_label():
    rows = rw.normalize('risk_share_reduction', [
        {'code': '002268', 'name': '电科网安', 'type': 4, 'content': '10日涨幅偏离值94.11%', 'time': '2026-12-15'},
        {'code': '688511', 'name': '天微电子', 'type': '3', 'content': '风险警示', 'time': '2026-12-15'},
    ])
    assert rows[0]['type'] == 4 and rows[0]['type_label'] == '严重异动提醒'
    assert rows[1]['type'] == 3 and rows[1]['type_label'] == '风险监控'


def test_margin_rows_map_financing_and_short_fields():
    rows = rw.normalize('trade_margin_detail', [
        {'t': '2026-12-15', 'dm': '000001', 'mc': '平安银行', 'rzye': 4226962216,
         'rzmre': 331421797, 'rzche': 0, 'rqyl': 19835637, 'rqmcl': 59700, 'rqchl': 0}])
    assert rows[0]['code'] == '000001' and rows[0]['date'] == '2026-12-15'
    assert rows[0]['financing_balance'] == 4226962216 and rows[0]['short_volume'] == 19835637


def test_release_clock_only_blocks_today_before_1540():
    at_early = datetime(2026, 12, 15, 15, 0, tzinfo=SH)
    at_due = datetime(2026, 12, 15, 15, 40, tzinfo=SH)
    assert rw._released('trade_unlock', at_early, '2026-12-15') is False
    assert rw._released('trade_unlock', at_due, '2026-12-15') is True
    # 历史日期不受时钟影响（能不能读到由归档决定）
    assert rw._released('trade_unlock', at_early, '2026-12-12') is True
    # 减持是上午 9:26 起有数据，不受 15:40 门控
    assert rw._released('risk_share_reduction', at_early, '2026-12-15') is True


def test_source_entry_messages_for_pending_error_and_ready():
    now = datetime(2026, 12, 15, 15, 0, tzinfo=SH)
    pending = rw._source_entry('trade_unlock', None, '2026-12-15', now)
    assert pending['status'] == 'pending' and '15:40' in pending['reason']

    failed = rw._source_entry('risk_share_reduction', {'status': 'error'}, '2026-12-15', now)
    assert failed['status'] == 'error' and failed['rows'] == 0

    empty = rw._source_entry('trade_unlock', {'status': 'empty', 'payload': []}, '2026-12-15', now)
    assert empty['status'] == 'empty'

    fired = datetime(2026, 12, 15, 16, 0, tzinfo=SH)
    ready = rw._source_entry('trade_unlock', {'status': 'ready', 'fetched_at': fired, 'payload': [
        {'dm': '001369', 'mc': '双欣材料', 'rdate': '2026-12-30'}]}, '2026-12-15', fired)
    assert ready['status'] == 'ready' and ready['rows'] == 1 and ready['items'][0]['code'] == '001369'

    old = rw._source_entry('trade_unlock', None, '2026-12-11', fired)
    assert old['status'] == 'missing' and '历史' in old['reason']


@pytest.mark.asyncio
async def test_refresh_never_backfills_history_and_respects_release_gate(monkeypatch):
    called = []

    async def fake_fetch(api, day):
        called.append((api, day))
        return dict(ok=True, data=[], msg='')

    async def fake_stored(day):
        return {}

    async def fake_save(*a, **k):
        return None

    monkeypatch.setattr(rw, '_fetch', fake_fetch)
    monkeypatch.setattr(rw, '_stored', fake_stored)
    from app.services import workbench as wb
    monkeypatch.setattr(wb, 'save_evidence', fake_save)

    # 历史日期：任何接口都不调用
    await rw.refresh('2026-12-12')
    assert called == []

    # 当天：四个接口都会被尝试（发布时钟已过时不在这里验证）
    await rw.refresh(datetime.now(SH).date().isoformat())
    assert {api for api, _ in called} <= set(rw.ALL)


def test_daily_tips_expand_stock_keys_and_skip_fund_announcements():
    payload = {
        't': '2026-12-17',
        'tp': ['(301363) 美好医疗：停牌起始日：2026-12-17'],
        'gddh': ['(300692) 中赋科技：召开2026年度第4次临时股东大会'],
        'djr': ['(603183) 建研院：2026年三季度分红登记日'],
        'jjfp': ['(515300) 嘉实沪深300红利低波：基金收益分配款发放日'],
        'shgg': ['(605305) 中际联合：关于为全资子公司提供担保的进展公告'],
    }
    rows = rw.normalize('trade_daily_tips', payload)
    codes = {r['code'] for r in rows}
    assert codes == {'301363', '300692', '603183'}
    by_code = {r['code']: r for r in rows}
    assert by_code['301363']['kind'] == '停牌'
    assert by_code['300692']['kind'] == '股东大会'
    assert '2026年度第4次临时股东大会' in by_code['300692']['content']
    # 基金发放日与沪深公告不进个股风险页
    assert all(r['kind'] in rw.TIPS_STOCK_KEYS.values() for r in rows)

