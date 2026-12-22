"""龙虎榜坐席的游资风格标注（lhb_trader_names）与不编造/不改写归档。"""
import asyncio

from app.services import trader_styles as ts


def _cache(tmp_path, monkeypatch, payload):
    monkeypatch.setattr(ts, 'CACHE', tmp_path / 'trader_styles.json')
    ts.reset()
    ts._write(payload)


def test_annotate_marks_seat_style_from_cached_list_and_keeps_archive_intact(tmp_path, monkeypatch):
    _cache(tmp_path, monkeypatch, dict(day='2026-12-15', count=2,
              styles={'量化打板': '程序化打板，隔日冲高卖出', '温州帮': '短线资金'},
              fetched_at='2026-12-15T17:45:00+08:00'))
    body = {'items': [{'code': '300278', 'buy_seats': [
        {'name': '开源证券西安西大街', 'trader': '量化打板', 'amount': 1.0},
        {'name': '某营业部', 'trader': '未知游资', 'amount': 2.0}], 'sell_seats': []}]}
    out = ts.annotate(body)
    seats = out['items'][0]['buy_seats']
    assert seats[0]['style'].startswith('程序化打板')
    assert seats[1]['style'] is None
    assert 'style' not in body['items'][0]['buy_seats'][0]     # 原始 body 不被改写
    assert out['trader_styles'] == {'day': '2026-12-15', 'count': 2, 'fetched_at': '2026-12-15T17:45:00+08:00'}


def test_ensure_keeps_the_old_list_when_upstream_fails(tmp_path, monkeypatch):
    _cache(tmp_path, monkeypatch, dict(day='2026-12-15', count=1,
              styles={'量化打板': '旧名录'}, fetched_at='2026-12-15T17:45:00+08:00'))
    from app.liangmai.client import liangmai

    async def fail(*args, **kwargs):
        return {'ok': False, 'code': '502', 'data': None}

    monkeypatch.setattr(liangmai, 'call', fail)
    out = asyncio.run(ts.ensure(day='2026-12-16'))
    assert out['styles'] == {'量化打板': '旧名录'} and out['day'] == '2026-12-15'


def test_ensure_parses_names_and_styles_and_caches_by_day(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, 'CACHE', tmp_path / 'trader_styles.json')
    ts.reset()
    from app.liangmai.client import liangmai

    async def ok(api, params, **kwargs):
        assert api == 'lhb_trader_names'
        return {'ok': True, 'code': 0, 'data': [
            {'youziName': '上海超短帮', 'cpfg': '以超短线暴力打法为主'},
            {'youziName': '量化基金', 'cpfg': '程序化交易'}]}

    monkeypatch.setattr(liangmai, 'call', ok)
    out = asyncio.run(ts.ensure(day='2026-12-16'))
    assert out['day'] == '2026-12-16' and out['count'] == 2
    assert ts.styles()['量化基金'] == '程序化交易'


def test_new_endpoints_are_registered_as_research_core():
    from app.services.data_purpose import purpose
    from app.services.data_browser import CATALOG
    for api in ('market_limit_perf', 'auction_limit_perf', 'lhb_trader_names', 'trade_daily_tips'):
        assert purpose(api, CATALOG[api])['tier'] == '短线核心'
