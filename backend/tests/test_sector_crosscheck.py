"""量脉交叉核验接口接入：采集排程、收件核验、用途登记。

sector_csrc_industry/sector_concept_list 只作同花顺主目录的交叉核验；
sector_index_list/sector_primary_list 是每日16:20更新的基础目录；
trade_daily_tips 是每日15:40发布的单条字典（停牌/退市风险/异动提示），收盘复盘取用。
全部不进入策略计分，不替换主目录。
"""
import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from app.services import workbench as wb
from app.services.data_evidence import SH
from app.services.market_panels import qualified_source
from app.services import research_receipts as rr

DAY = '2026-12-15'
BOARD_APIS = ('sector_csrc_industry', 'sector_concept_list', 'sector_index_list', 'sector_primary_list')


def board_row(**extra):
    return {'t': DAY + '15:39:57', 'mc': '半导体', 'dm': 'BK1036', 'jj': 2176.31,
            'zdf': 1.82, 'jlr': 4324874240, 'lzgmc': '北方华创', 'lzgdm': '002371', **extra}


# ---------- 收件核验（纯函数，无数据库） ----------

def test_sector_board_rows_are_verified_by_their_own_source_date():
    good = [board_row(), board_row(mc='农业综合Ⅲ', dm='BK1506', zdf=-2.3)]
    stale = [board_row(t='2026-12-1415:39:57')]
    stamp = DAY + 'T17:35:00+08:00'
    for api in ('sector_csrc_industry', 'sector_concept_list'):
        assert qualified_source(api, good, DAY, stamp) == good
        assert qualified_source(api, stale, DAY, stamp) is None
        # 混日批次只保留当日行，缺涨跌幅/名称的行剔除。
        mixed = good + stale + [board_row(mc='  '), board_row(zdf=None)]
        assert qualified_source(api, mixed, DAY, stamp) == good
        assert qualified_source(api, [], DAY, stamp) is None


def test_sector_catalog_requires_same_day_receipt_after_1620():
    rows = [{'dm': '101075.BKZS', 'mc': 'GNPM2.5', 'jys': 'BK'}]
    for api in ('sector_index_list', 'sector_primary_list'):
        assert qualified_source(api, rows, DAY, DAY + 'T17:35:00+08:00') == rows
        # 16:20 发布前的收件是昨日目录，不得当作当日。
        assert qualified_source(api, rows, DAY, DAY + 'T15:45:00+08:00') is None
        # 隔日收件不能冒充当日目录。
        assert qualified_source(api, rows, DAY, '2026-12-16T09:00:00+08:00') is None
        assert qualified_source(api, [{'mc': ' '}], DAY, DAY + 'T17:35:00+08:00') is None


def test_trade_daily_tips_is_one_dated_record():
    payload = {'t': DAY, 'tp': ['(603359) *ST东珠：停牌公告'], 'gddh': []}
    assert qualified_source('trade_daily_tips', payload, DAY, DAY + 'T15:45:30+08:00') == [payload]
    assert qualified_source('trade_daily_tips', {**payload, 't': '2026-12-14'}, DAY,
                            DAY + 'T15:45:30+08:00') is None
    assert qualified_source('trade_daily_tips', [payload], DAY, DAY + 'T15:45:30+08:00') is None


def test_receipt_contract_matches_empty_params_only():
    for api in ('trade_daily_tips', *BOARD_APIS):
        assert rr.contract(api, {}, DAY, DAY) == (DAY, api)
        assert rr.contract(api, {'trade_date': DAY}, DAY, DAY) is None
        # 目录/行情快照无日期参数，不能按历史日重建。
        assert rr.contract(api, {}, '2026-12-10', DAY) == ('2026-12-10', api)


def test_refresh_before_release_does_not_pass_yesterday_tips_as_today(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime as _dt
    from app.services import data_browser as b
    monkeypatch.setattr(b, 'ROOT', tmp_path/'research')

    class Clock(_dt):
        @classmethod
        def now(cls, tz=None):
            return _dt(2026, 12, 15, 14, 42, tzinfo=SH).astimezone(tz)

    monkeypatch.setattr(b, 'datetime', Clock)

    async def call(api, *args, **kwargs):
        return {'ok': True, 'code': 0, 'data': {'t': '2026-12-14', 'tp': ['昨日停牌']},
                '_meta': {'fetchedAt': '2026-12-15T14:42:00+08:00'}}

    monkeypatch.setattr(b.liangmai, 'call', call)
    out = asyncio.run(b.query('trade_daily_tips', {}, True, context_day=DAY))
    assert out['status'] == 'empty' and out['total_rows'] == 0
    assert any('15:40' in w for w in out['warnings'])


def test_purpose_registers_cross_check_tier():
    from app.services.data_browser import CATALOG
    from app.services.data_purpose import purpose
    for api in BOARD_APIS:
        p = purpose(api, CATALOG[api])
        assert p['tier'] == '交叉核验'
        assert '不替换' in p['purpose'] or '目录' in p['purpose']
    assert purpose('trade_daily_tips', CATALOG['trade_daily_tips'])['tier'] == '短线核心'


def test_api_info_lists_new_evidence():
    for api in ('trade_daily_tips', *BOARD_APIS):
        assert api in wb.API_INFO


# ---------- 采集排程（隔离引擎，仿 test_sampling_window） ----------

class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 15, 17, 35, tzinfo=SH).astimezone(tz)


@pytest.fixture
def isolated(monkeypatch):
    from app.services import market_feed
    calls = []

    async def call(api, params, ttl=0):
        calls.append((api, ttl))
        data = {'t': DAY, 'tp': ['x']} if api == 'trade_daily_tips' else [board_row()]
        return {'ok': True, 'data': data}

    execute = AsyncMock()

    @asynccontextmanager
    async def begin():
        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(wb, 'datetime', _Clock)
    monkeypatch.setattr(wb, 'engine', SimpleNamespace(begin=begin))
    monkeypatch.setattr(wb, 'COLLECT_LOCK', asyncio.Lock())
    monkeypatch.setattr(wb, 'save_evidence', AsyncMock(return_value={'status': 'ready'}))
    monkeypatch.setattr(wb, 'update_job', AsyncMock())
    monkeypatch.setattr(wb, 'evidence', AsyncMock(return_value={}))
    monkeypatch.setattr(market_feed, 'refresh', AsyncMock(return_value={'status': 'local'}))
    monkeypatch.setattr(wb.liangmai, 'call', call)
    return calls


async def test_review_stage_collects_trade_daily_tips_and_boards(isolated):
    await wb.collect('job-review', DAY, 'review', [])
    apis = dict(isolated)
    # 交易提示每日15:40发布，只能收盘复盘取当日；盘前拿到的是昨日，会被拒收。
    assert apis['trade_daily_tips'] == 3600
    for api in BOARD_APIS:
        assert api in apis, api
    # 基础目录每日16:20更新，长TTL避免同日重复消耗额度。
    assert apis['sector_index_list'] == 21600
    assert apis['sector_primary_list'] == 21600
    # 行情快照按收件核验，不留长缓存。
    assert apis['sector_csrc_industry'] == 0


async def test_pre_stage_does_not_collect_yesterday_tips(isolated, monkeypatch):
    from app.services import auction_evidence
    monkeypatch.setattr(auction_evidence, 'collect', AsyncMock(return_value={'ok': False}))
    await wb.collect('job-pre', DAY, 'pre', [])
    apis = [api for api, _ in isolated]
    assert 'trade_daily_tips' not in apis
    assert not any(api in BOARD_APIS for api in apis)


# ---------- 落库（一次性数据库） ----------

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='disposable database only')
async def test_save_evidence_counts_dict_tips_as_one_record():
    from app.database import engine
    try:
        item = await wb.save_evidence('trade_daily_tips', DAY,
                                      {'ok': True, 'data': {'t': DAY, 'tp': ['(603359) 停牌']}})
        assert item['status'] == 'ready' and item['rows'] == 1
        ev = await wb.evidence(DAY)
        assert ev['trade_daily_tips']['payload']['t'] == DAY
        # 15:40发布前的收件 t=昨日：只能记 empty，不得用昨日内容冒充当日。
        item = await wb.save_evidence('trade_daily_tips', DAY,
                                      {'ok': True, 'data': {'t': '2026-12-14', 'tp': ['昨日']}})
        assert item['status'] == 'empty' and item['rows'] == 0
        assert '15:40' in item['message']
        # 失败刷新不得抹掉已核验的提示。
        await wb.save_evidence('trade_daily_tips', DAY, {'ok': False, 'code': '429', 'data': None})
        ev = await wb.evidence(DAY)
        assert ev['trade_daily_tips']['status'] == 'error'
        item = await wb.save_evidence('sector_csrc_industry', DAY, {'ok': True, 'data': [board_row()]})
        assert item['status'] == 'ready' and item['rows'] == 1
    finally:
        await engine.dispose()

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='disposable database only')
async def test_save_evidence_guards_sector_board_and_catalog_release_time():
    """写路径与读路径同一条核验：昨日板块行情、16:20前的目录都不许写成当日 ready。"""
    from app.database import engine
    try:
        stale = [board_row(t='2026-12-1415:39:57')]
        item = await wb.save_evidence('sector_csrc_industry', DAY, {'ok': True, 'data': stale})
        assert item['status'] == 'empty' and item['rows'] == 0
        assert '2026-12-14' in item['message'] and '15:40' in item['message']
        item = await wb.save_evidence('sector_concept_list', DAY, {'ok': True, 'data': stale})
        assert item['status'] == 'empty' and item['rows'] == 0

        catalog = [{'dm': '101075.BKZS', 'mc': 'GNPM2.5', 'jys': 'BK'}]
        early = {'ok': True, 'data': catalog, '_meta': {'fetchedAt': DAY + 'T15:46:00+08:00'}}
        item = await wb.save_evidence('sector_index_list', DAY, early)
        assert item['status'] == 'empty' and item['rows'] == 0
        assert '16:20' in item['message']
        late = {'ok': True, 'data': catalog, '_meta': {'fetchedAt': DAY + 'T17:35:00+08:00'}}
        item = await wb.save_evidence('sector_index_list', DAY, late)
        assert item['status'] == 'ready' and item['rows'] == 1
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='disposable database only')
async def test_local_fallback_refuses_unverified_same_day_payload():
    """库里残留的昨日 ready 行不能经 local_fallback 变成“今日本地证据”。"""
    from app.database import engine
    from sqlalchemy import text
    try:
        async with engine.begin() as c:
            await c.execute(text("""INSERT INTO wb_evidence(api,trade_date,status,payload,row_count,message)
                VALUES('sector_csrc_industry',:d,'ready',CAST(:p AS JSONB),1,'legacy stale')
                ON CONFLICT(api,trade_date) DO UPDATE SET status='ready',payload=EXCLUDED.payload"""),
                {'d': DAY, 'p': __import__('json').dumps([board_row(t='2026-12-1415:39:57')])})
        failure = {'ok': False, 'code': '500', 'data': None}
        out = await wb.local_fallback('sector_csrc_industry', DAY, failure)
        assert out is failure
        # 源日期正确的同日本地证据仍可回落，并明确标 local。
        async with engine.begin() as c:
            await c.execute(text("""UPDATE wb_evidence SET payload=CAST(:p AS JSONB)
                WHERE api='sector_csrc_industry' AND trade_date=:d"""),
                {'d': DAY, 'p': __import__('json').dumps([board_row()])})
        out = await wb.local_fallback('sector_csrc_industry', DAY, failure)
        assert out.get('ok') and out.get('_local') is True
    finally:
        await engine.dispose()
