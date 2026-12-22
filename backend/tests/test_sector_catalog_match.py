"""同花顺板块目录名称匹配：只做精确匹配，不做包含匹配（申万行业名与同花顺行业名不是一套）。"""
import asyncio

import pytest
from fastapi import HTTPException

from app.services import sector_catalog as cat

CATALOG = {
    'day': '2026-12-16',
    'industries': [
        {'code': '881121', 'name': '半导体', 'kind': 'industry'},
        {'code': '881122', 'name': '光学光电子', 'kind': 'industry'},
        {'code': '881271', 'name': 'IT服务', 'kind': 'industry'},
        {'code': '881101', 'name': '种植业与林业', 'kind': 'industry'},
    ],
    'concepts': [
        {'code': '885311', 'name': '智能电网', 'kind': 'concept'},
        {'code': '885001', 'name': '芯片概念', 'kind': 'concept'},
    ],
}


@pytest.fixture(autouse=True)
def _catalog(monkeypatch):
    monkeypatch.setattr(cat, 'catalog', lambda: CATALOG)


def test_exact_name_or_code_only():
    assert cat.find('半导体')['code'] == '881121'
    assert cat.find('881121')['code'] == '881121'
    # 申万一级「电子」不是同花顺行业名：不能错配成 光学光电子
    assert cat.find('电子') is None
    assert cat.find('计算机') is None
    assert cat.find('半导体及元件') is None


def test_candidates_list_and_sort():
    got = [x['name'] for x in cat.candidates('电子')]
    assert got == ['光学光电子']
    assert [x['name'] for x in cat.candidates('半导')] == ['半导体']
    assert cat.candidates('不存在') == []
    # 概念也能作为候选（kind != industry）
    assert any(x['name'] == '芯片概念' for x in cat.candidates('芯片'))


def test_sector_kline_endpoint_lists_candidates_instead_of_wrong_sector(monkeypatch):
    from app.routers import workbench as wb_router
    import app.services.sector_catalog as sc
    monkeypatch.setattr(sc, 'catalog', lambda: CATALOG)
    with pytest.raises(HTTPException) as err:
        asyncio.run(wb_router.sector_kline_endpoint(code=None, name='电子', period='1', days=10))
    detail = err.value.detail
    assert err.value.status_code == 404
    assert '同花顺板块目录没有「电子」' in detail and '光学光电子' in detail
    assert '光学光电子（881122）' in detail
