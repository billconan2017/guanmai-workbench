"""柚子第三批行情类接口：字段归一、日期核验、聚合摘要。"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.youzi import market as mkt

DAY = '2026-12-15'


def daily_row(**extra):
    return {'code': '000001.SZ', 'date': DAY, 'open': 11.93, 'high': 12.01, 'low': 11.9,
            'close': 11.91, 'volume': 97023200.0, 'amount': 1158934628.95, 'turnover_rate': 0.5,
            'high_limit': 13.16, 'low_limit': 10.76, 'avg_price': 11.9449,
            'prev_close': 11.96, 'is_paused': 0.0, 'is_st': 0.0, 'factor': 148.0862, **extra}


def test_code6_keeps_index_codes_and_strips_exchange_suffix():
    assert mkt.code6('000001.SZ') == '000001'
    assert mkt.code6('603370.SH') == '603370'
    assert mkt.code6('1.000001') == '1.000001'
    assert mkt.code6('600171') == '600171'


def test_normalize_market_daily_features():
    rows = mkt.normalize_market_daily([
        daily_row(),
        daily_row(code='603370.SH', close=36.58, high_limit=36.58, low_limit=29.93, prev_close=33.25),
        daily_row(code='000002.SZ', close=8.0, prev_close=8.0, is_paused=1.0, is_st=1.0,
                  high_limit=None, low_limit=None),
    ])
    assert [r['code'] for r in rows] == ['000001', '603370', '000002']
    first = rows[0]
    assert first['high_limit'] == 13.16 and first['low_limit'] == 10.76 and first['factor'] == 148.0862
    assert first['is_paused'] is False and first['is_st'] is False
    assert first['pct'] == round((11.91 / 11.96 - 1) * 100, 3)
    assert rows[1]['close'] == rows[1]['high_limit']  # 涨停判定用
    assert rows[2]['is_paused'] is True and rows[2]['is_st'] is True
    summary = mkt.market_daily_summary(rows)
    assert summary['count'] == 3
    assert summary['limit_up'] == 1 and summary['limit_down'] == 0
    assert summary['paused'] == 1 and summary['st'] == 1
    assert summary['with_limit_prices'] == 2


def test_market_daily_rejects_mismatched_source_date(monkeypatch):
    """上游返回昨日行时不得写成所选日证据。"""
    monkeypatch.setattr(mkt, '_read_archive', AsyncMock(return_value=None))
    monkeypatch.setattr(mkt, '_write_archive', AsyncMock())
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={
        'ok': True, 'code': 0, 'msg': '', 'data': [daily_row(date='2026-12-14')]}))
    out = asyncio.run(mkt.market_daily('2026-12-15', refresh=True))
    assert out['status'] == 'empty' and out['rows'] == []
    assert '2026-12-14' in out['reason']
    mkt._write_archive.assert_not_awaited()


def test_market_daily_empty_when_not_published(monkeypatch):
    monkeypatch.setattr(mkt, '_read_archive', AsyncMock(return_value=None))
    monkeypatch.setattr(mkt, '_write_archive', AsyncMock())
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={
        'ok': True, 'code': 0, 'msg': '', 'data': []}))
    out = asyncio.run(mkt.market_daily('2026-12-16', refresh=True))
    assert out['status'] == 'empty' and out['rows'] == []
    assert '尚未发布' in out['reason']


def test_limit_prices_indexes_by_code(monkeypatch):
    rows = mkt.normalize_market_daily([daily_row()])
    monkeypatch.setattr(mkt, 'market_daily', AsyncMock(return_value={
        'ok': True, 'status': 'ready', 'day': DAY, 'rows': rows}))
    out = asyncio.run(mkt.limit_prices(DAY))
    assert out['count'] == 1
    assert out['prices']['000001']['high_limit'] == 13.16
    assert out['prices']['000001']['low_limit'] == 10.76
    assert out['prices']['000001']['prev_close'] == 11.96


def test_normalize_minute_groups_and_sorts():
    rows = mkt.normalize_minute([
        {'code': '600171', 'time': '2026-12-16 09:31:00', 'open': 25.9, 'high': 26.0, 'low': 25.8,
         'close': 25.95, 'volume': 1000, 'turnover': 2.6e7, 'avg_price': 25.9},
        {'code': '600171', 'time': '2026-12-16 09:30:00', 'open': 25.88, 'high': 25.9, 'low': 25.8,
         'close': 25.88, 'volume': 500, 'turnover': 1.3e7, 'avg_price': 25.88},
        {'code': '1.000001', 'time': '2026-12-16 09:30:00', 'open': 3621.1, 'high': 3621.2,
         'low': 3620.0, 'close': 3621.1, 'volume': 1000, 'turnover': 1.0e9, 'avg_price': 3620.9},
    ])
    assert sorted(rows) == ['1.000001', '600171']
    assert [r['t'] for r in rows['600171']] == ['2026-12-16 09:30:00', '2026-12-16 09:31:00']
    assert rows['600171'][0]['amount'] == 1.3e7


def test_normalize_stock_kline_uses_chinese_fields():
    rows = mkt.normalize_stock_kline([
        {'日期': '2026-12-02', '代码': '600171', '开盘': 19.5, '最高': 19.6, '最低': 19.3,
         '收盘': 19.4, '成交量（手）': 1000, '成交额': 1.94e7, '振幅': 1.5, '涨跌幅': 0.8, '换手率': 1.1},
        {'日期': '2026-12-01', '代码': '600171', '开盘': 19.3, '最高': 19.5, '最低': 19.1,
         '收盘': 19.23, '成交量（手）': 900, '成交额': 1.73e7, '振幅': 2.0, '涨跌幅': -2.6, '换手率': 1.0},
    ])
    assert [r['t'] for r in rows['600171']] == ['2026-12-01', '2026-12-02']
    assert rows['600171'][1]['volume'] == 1000 and rows['600171'][1]['amount'] == 1.94e7
    assert rows['600171'][1]['pct'] == 0.8


def test_normalize_bid_ask_five_levels_and_flows():
    row = {'代码': '600171'}
    for i in range(1, 6):
        row[f'买{i}价'] = 25 + i / 100
        row[f'买{i}量'] = 1000.0 * i
        row[f'卖{i}价'] = 25.1 + i / 100
        row[f'卖{i}量'] = 2000.0 * i
    row.update({'最新': 25.25, '均价': 26.02, '涨幅': -1.14, '涨跌': -0.29, '总手': 1144516.0,
                '金额': 2977856987.0, '换手': 16.14, '量比': 2.36, '最高': 27.91, '最低': 24.3,
                '今开': 25.88, '昨收': 25.54, '涨停': 28.09, '跌停': 22.99, '外盘': 598717.0,
                '内盘': 545800.0, '委比': 65.53, '委差': 3401.0,
                '主力流入': 840013765.0, '主力流出': 1206704704.0, '主力净额': -366690939.0,
                '超大单流入': 1.0, '超大单流出': 2.0, '超大单净额': -1.0,
                '大单流入': 1.0, '大单流出': 2.0, '大单净额': -1.0,
                '中单流入': 1.0, '中单流出': 2.0, '中单净额': -1.0,
                '小单流入': 1.0, '小单流出': 2.0, '小单净额': 1.0})
    out = mkt.normalize_bid_ask([row])
    assert len(out) == 1
    item = out[0]
    assert item['code'] == '600171' and item['price'] == 25.25
    assert item['high_limit'] == 28.09 and item['low_limit'] == 22.99
    assert len(item['bids']) == 5 and len(item['asks']) == 5
    assert item['bids'][0] == {'price': 25.01, 'volume': 1000.0}
    assert round(item['asks'][4]['price'], 2) == 25.15 and item['asks'][4]['volume'] == 10000.0
    assert item['flows']['main']['net'] == -366690939.0
    assert item['flows']['small']['net'] == 1.0


def test_normalize_fund_daily_and_summary():
    rows = mkt.normalize_fund_daily([
        {'code': '000001', 'name': '平安银行', 'date': '2026-12-16', 'uptime': '2026-12-16 15:02:51',
         '最新价': 11.85, '涨跌幅': -0.5, '主力净额': -120415168.0, '主力净占比': -8.86,
         '超大单净额': -35552528.0, '超大单净占比': -2.62, '大单净额': -84862640.0, '大单净占比': -6.24,
         '中单净额': 98795664.0, '中单净占比': 7.27, '小单净额': 21619504.0, '小单净占比': 1.59},
        {'code': '600000', 'name': '浦发银行', 'date': '2026-12-16', 'uptime': '2026-12-16 15:02:51',
         '最新价': 10.0, '涨跌幅': 1.0, '主力净额': 5000.0, '主力净占比': 1.0},
    ])
    assert rows[0]['main'] == -120415168.0 and rows[0]['main_pct'] == -8.86
    summary = mkt.fund_daily_summary(rows)
    assert summary['date'] == '2026-12-16' and summary['count'] == 2
    assert summary['main_net_total'] == -120410168.0
    assert summary['top_inflow'][0]['code'] == '600000'
    assert summary['top_outflow'][0]['code'] == '000001'


def test_normalize_news_sorted_desc_and_fields():
    rows = mkt.normalize_news([
        {'id': '1', 'date': '2026-12-16', 'showTime': '2026-12-16 09:00:00', 'mediaName': '甲',
         'title': '早', 'summary': 'S', 'uniqueUrl': 'http://x/1'},
        {'id': '2', 'date': '2026-12-16', 'showTime': '2026-12-16 10:00:00', 'mediaName': '乙',
         'title': '晚', 'summary': 'S2', 'uniqueUrl': 'http://x/2'},
    ])
    assert [r['id'] for r in rows] == ['2', '1']
    assert rows[0]['show_time'] == '2026-12-16 10:00:00'
    assert rows[0]['media'] == '乙' and rows[0]['url'] == 'http://x/2'


def test_code_names_cache_and_validation(monkeypatch):
    mkt.reset()
    call = AsyncMock(return_value={'ok': True, 'code': 0, 'msg': '', 'data': [
        {'code': '881101.TI', 'name': '种植业与林业', 'start_date': '2007-08-01',
         'end_date': '2200-01-01', 'type': '行业板块', 'update_time': '2026-12-15 21:06:45'}]})
    monkeypatch.setattr(mkt.youzi, 'call', call)
    first = asyncio.run(mkt.code_names('行业概念'))
    second = asyncio.run(mkt.code_names('行业概念'))
    assert first['ok'] and first['count'] == 1 and first['rows'][0]['code'] == '881101.TI'
    assert second['cached'] is True
    assert call.await_count == 1
    bad = asyncio.run(mkt.code_names('不存在'))
    assert bad['ok'] is False and bad['status'] == 'missing'
    mkt.reset()


def test_trading_days_reports_last_elapsed(monkeypatch):
    mkt.reset()
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={
        'ok': True, 'code': 0, 'msg': '', 'data': [
            {'trade_date': '2026-12-15'}, {'trade_date': '2026-12-16'}, {'trade_date': '2028-12-11'}]}))
    out = asyncio.run(mkt.trading_days())
    assert out['count'] == 3 and out['first'] == '2026-12-15' and out['last'] == '2028-12-11'
    assert out['last_elapsed'] == '2026-12-16'
    mkt.reset()


def test_error_envelopes_keep_source_marker(monkeypatch):
    mkt.reset()
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={
        'ok': False, 'code': 'timeout', 'msg': '柚子接口超时', 'data': []}))
    for coro in (mkt.minute(['600171']), mkt.stock_kline(['600171']),
                 mkt.bid_ask(['600171']), mkt.fund_daily(), mkt.news(), mkt.trading_days()):
        out = asyncio.run(coro)
        assert out['ok'] is False and out['source'] == 'youzi' and out['status'] == 'error'

def test_collector_registers_youzi_market_daily_jobs():
    """16:30/17:30/18:30 三次尝试归档柚子全市场日K，采到当日才算成功。"""
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / 'app' / 'chart_feed' / 'collector.py'
    text = src.read_text(encoding='utf-8')
    assert 'youzi_market_daily' in text
    assert "for hour in (16, 17, 18):" in text
    assert "id=f'youzi-market-daily-{hour:02d}30'" in text
    assert 'await youzi_market.market_daily(day, refresh=True)' in text

def test_market_daily_rankings_and_empty_day():
    rows = mkt.normalize_market_daily([
        daily_row(),
        daily_row(code='603370.SH', close=36.58, high_limit=36.58, low_limit=29.93, prev_close=33.25),
        daily_row(code='000002.SZ', close=7.6, prev_close=8.0, high_limit=None, low_limit=None),
        daily_row(code='000003.SZ', close=9.0, prev_close=10.0, high_limit=None, low_limit=None,
                  is_paused=1.0, is_st=1.0),
    ])
    rank = mkt.market_daily_rankings(rows, limit=2)
    assert [r['code'] for r in rank['top_gainers']] == ['603370', '000001']
    assert [r['code'] for r in rank['top_losers']] == ['000003', '000002']
    assert [r['code'] for r in rank['limit_up']] == ['603370']
    assert rank['limit_down'] == []
    assert rank['paused'] == ['000003'] and rank['st_count'] == 1
    assert mkt.market_daily_rankings([])['top_gainers'] == []
    # 空日返回 rankings=None，不伪造榜单
    assert mkt.attach_rankings({'status': 'empty', 'rows': []})['rankings'] is None


def test_sector_fund_normalize_and_summary():
    raw = [
        {'code': '881101.TI', 'date': '2026-12-16', '名称': '种植业与林业', '现价': '3826.6',
         '涨跌幅': '-0.21', '流入资金': '15.25', '流出资金': '12.57', '净额': '2.68',
         '公司家数': '29', '领涨股': '万向德农', '领涨股涨幅': '3.66', '领涨股当前价': '12.19',
         'id': '881101.TI2026-12-16', 'update_time': '2026-12-16 15:12:02'},
        {'code': '881102.TI', 'date': '2026-12-16', '名称': '养殖业', '现价': '1000',
         '涨跌幅': '1.5', '流入资金': '1.0', '流出资金': '3.0', '净额': '-2.0',
         '公司家数': '20', '领涨股': '牧原股份', '领涨股涨幅': '5.0', '领涨股当前价': '40.0',
         'update_time': '2026-12-16 15:12:02'},
    ]
    rows = mkt.normalize_sector_fund(raw)
    assert rows[0]['code'] == '881101' and rows[0]['source_code'] == '881101.TI'
    assert rows[0]['pct'] == -0.21 and rows[0]['net'] == 2.68 and rows[0]['companies'] == 29
    assert rows[0]['leader'] == '万向德农' and rows[0]['leader_pct'] == 3.66
    summary = mkt.sector_fund_summary(rows)
    assert summary['count'] == 2 and summary['date'] == '2026-12-16'
    assert summary['net_total'] == 0.68
    assert summary['inflow_count'] == 1 and summary['outflow_count'] == 1
    assert summary['top_inflow'][0]['name'] == '种植业与林业'
    assert summary['top_outflow'][0]['name'] == '养殖业'


def test_sector_fund_endpoint_validates_kind_and_date(monkeypatch):
    monkeypatch.setattr(mkt, '_write_sector_fund_archive', AsyncMock())
    monkeypatch.setattr(mkt, '_read_archive', AsyncMock(return_value=None))
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={
        'ok': True, 'code': 0, 'msg': '', 'data': [
            {'code': '881101.TI', 'date': '2026-12-16', '名称': '种植业与林业', '净额': '2.68'}]}))
    good = asyncio.run(mkt.sector_fund('industry'))
    assert good['ok'] and good['status'] == 'ready' and good['count'] == 1
    assert good['day'] == '2026-12-16'
    other_day = asyncio.run(mkt.sector_fund('industry', '2026-12-15'))
    assert other_day['status'] == 'empty' and other_day['rows'] == []
    assert other_day['upstream_dates'] == ['2026-12-16']
    bad = asyncio.run(mkt.sector_fund('nope'))
    assert bad['ok'] is False and bad['status'] == 'missing'


def test_sector_fund_archives_matching_day_and_reads_history_from_archive(monkeypatch):
    """源接口只保留最新一个已发布交易日：行内日期==请求日才归档，历史日期只读归档。"""
    written = {}

    async def fake_write(kind, day, data):
        written[(kind, day)] = data

    monkeypatch.setattr(mkt, '_write_sector_fund_archive', fake_write)
    monkeypatch.setattr(mkt, '_read_archive', AsyncMock(return_value=None))
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={
        'ok': True, 'code': 0, 'msg': '', 'data': [
            {'code': '881101.TI', 'date': '2026-12-16', '名称': '种植业与林业', '净额': '2.68'}]}))
    out = asyncio.run(mkt.sector_fund('industry', '2026-12-16'))
    assert out['status'] == 'ready' and written[('industry', '2026-12-16')]['source_date'] == '2026-12-16'

    # 请求日与上游日期不符：返回 empty，且不写错日的归档
    written.clear()
    miss = asyncio.run(mkt.sector_fund('industry', '2026-12-15'))
    assert miss['status'] == 'empty' and not written

    # 历史日期命中归档：不打上游
    async def boom(*a, **k):
        raise AssertionError('命中归档时不应打上游')

    monkeypatch.setattr(mkt.youzi, 'call', boom)
    monkeypatch.setattr(mkt, '_read_archive', AsyncMock(return_value={
        'rows': [{'code': '881101', 'date': '2026-12-15', 'name': '种植业与林业', 'net': 1.0}],
        'summary': None, 'source_date': '2026-12-15', 'fetched_at': '2026-12-15T15:25:00'}))
    hit = asyncio.run(mkt.sector_fund('industry', '2026-12-15'))
    assert hit['status'] == 'ready' and hit['cached'] is True and hit['count'] == 1


def test_fund_1min_archives_today_and_reads_history(monkeypatch):
    from datetime import datetime
    from app.services.data_evidence import SH
    from app.youzi import service as svc
    class TradingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 18, 10, 0, tzinfo=tz)

    monkeypatch.setattr(svc, 'datetime', TradingClock)
    today = TradingClock.now(SH).date().isoformat()
    written = {}

    async def fake_write(day, series):
        existing = written.get(day, {})
        written[day] = {**existing, **series}

    monkeypatch.setattr(svc, '_write_fund_1min_archive', fake_write)
    monkeypatch.setattr(svc, '_read_fund_1min_archive', AsyncMock(return_value=None))
    monkeypatch.setattr(svc.youzi, 'call', AsyncMock(return_value={'ok': True, 'code': 0, 'msg': '', 'data': [
        {'代码': '605011', '时间': f'{today} 09:31', '日期': today, '主力净流入': 100.0}]}))
    out = asyncio.run(svc.fund_1min(['605011']))
    assert out['status'] == 'ready' and today in written and '605011' in written[today]

    # 历史日期命中归档
    monkeypatch.setattr(svc, '_read_fund_1min_archive', AsyncMock(return_value={
        '605011': [{'t': '2026-12-16 09:31', 'date': '2026-12-16', 'main': 5.0}]}))
    old = asyncio.run(svc.fund_1min(['605011'], day='2026-12-16'))
    assert old['status'] == 'ready' and old['cached'] is True and old['series']['605011'][0]['main'] == 5.0
    # 没归档的历史日期：明确 missing
    missing = asyncio.run(svc.fund_1min(['600519'], day='2026-12-16'))
    assert missing['status'] == 'missing' and missing['codes'] == []


def test_usage_counter_resets_on_new_day(monkeypatch):
    from app.youzi.client import YouziClient
    client = YouziClient()
    assert client.usage()['remote_calls'] == 0
    client._count('/api_a/')
    client._count('/api_a/')
    client._count('/api_b/')
    usage = client.usage()
    assert usage['remote_calls'] == 3 and usage['by_path'] == {'/api_a/': 2, '/api_b/': 1}
    client._usage['day'] = '2000-01-01'
    assert client.usage()['remote_calls'] == 0

def test_call_retry_retries_only_transient_errors(monkeypatch):
    from app.youzi import client as yc
    calls = []

    async def fake_call(path, params=None, **kwargs):
        calls.append(path)
        if len(calls) < 3:
            return {'ok': False, 'code': 'http_500', 'msg': '查询错误', 'data': []}
        return {'ok': True, 'code': 0, 'msg': '', 'data': []}

    monkeypatch.setattr(yc.youzi, 'call', fake_call)
    result = asyncio.run(yc.call_retry('/api_x/', {}, method='POST', attempts=3, backoff=0))
    assert result['ok'] is True and len(calls) == 3

    calls.clear()

    async def timeout_call(path, params=None, **kwargs):
        calls.append(path)
        return {'ok': False, 'code': 'timeout', 'msg': '柚子接口超时', 'data': []}

    monkeypatch.setattr(yc.youzi, 'call', timeout_call)
    result = asyncio.run(yc.call_retry('/api_x/', {}, method='POST', attempts=3, backoff=0))
    assert result['ok'] is False and len(calls) == 1


def test_bid_ask_and_fund_1min_use_retry(monkeypatch):
    from app.youzi import client as yc, market as m, service as svc
    seen = []

    async def flaky(path, params=None, **kwargs):
        seen.append((path, kwargs.get('method')))
        if len([x for x in seen if x[0] == path]) == 1:
            return {'ok': False, 'code': 'http_500', 'msg': '查询错误', 'data': []}
        if path == m.BID_ASK_PATH:
            return {'ok': True, 'code': 0, 'msg': '', 'data': [{'代码': '605011', '最新': 17.0}]}
        return {'ok': True, 'code': 0, 'msg': '', 'data': [
            {'代码': '605011', '时间': '2026-12-16 09:30', '日期': '2026-12-16', '主力净流入': 100.0}]}

    monkeypatch.setattr(yc.youzi, 'call', flaky)
    board = asyncio.run(m.bid_ask(['605011']))
    assert board['ok'] is True and board['rows'][0]['code'] == '605011'
    fund = asyncio.run(svc.fund_1min(['605011']))
    assert fund['ok'] is True and fund['series']['605011'][0]['main'] == 100.0
    assert [p for p, _ in seen].count(m.BID_ASK_PATH) == 2
    assert [p for p, _ in seen].count(svc.FUND_1MIN_PATH) == 2


def test_fund_daily_archives_today_and_reads_history_from_archive(monkeypatch):
    """当日打上游并归档；历史日期只读归档，没归档就说 empty，绝不拿今日顶替。"""
    from datetime import datetime
    from app.services.data_evidence import SH
    today = datetime.now(SH).date().isoformat()
    written = {}

    async def fake_write(day, data):
        written[day] = data

    monkeypatch.setattr(mkt, '_write_fund_archive', fake_write)
    monkeypatch.setattr(mkt, '_read_archive', AsyncMock(return_value=None))
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={'ok': True, 'code': 0, 'msg': '', 'data': [
        {'code': '000001', 'name': '平安银行', 'date': today, '最新价': 11.85, '涨跌幅': -0.5, '主力净额': -120.0}]}))
    out = asyncio.run(mkt.fund_daily())
    assert out['status'] == 'ready' and out['count'] == 1 and out['day'] == today
    assert today in written and written[today]['source_date'] == today

    # 历史日期没有归档 → empty（不打上游）
    called = []

    async def boom(*a, **k):
        called.append(1)
        raise AssertionError('历史日期不应打上游')

    monkeypatch.setattr(mkt.youzi, 'call', boom)
    old = asyncio.run(mkt.fund_daily('2026-12-01'))
    assert old['status'] == 'empty' and old['rows'] == [] and not called

    # 历史日期有归档 → 读归档
    monkeypatch.setattr(mkt, '_read_archive', AsyncMock(return_value={
        'rows': [{'code': '000001', 'main': 5.0, 'date': '2026-12-01'}], 'summary': None,
        'source_date': '2026-12-01', 'fetched_at': '2026-12-01T16:32:00'}))
    hit = asyncio.run(mkt.fund_daily('2026-12-01'))
    assert hit['status'] == 'ready' and hit['cached'] is True and hit['count'] == 1


def test_fund_daily_rejects_mismatched_source_date(monkeypatch):
    from datetime import datetime
    from app.services.data_evidence import SH
    today = datetime.now(SH).date().isoformat()
    monkeypatch.setattr(mkt, '_write_fund_archive', AsyncMock())
    monkeypatch.setattr(mkt.youzi, 'call', AsyncMock(return_value={'ok': True, 'code': 0, 'msg': '', 'data': [
        {'code': '000001', 'name': '平安银行', 'date': '2026-12-16', '主力净额': 1.0}]}))
    out = asyncio.run(mkt.fund_daily(today))
    assert out['status'] == 'empty' and out['rows'] == []
    assert '不符' in out['reason']


def test_collector_registers_youzi_fund_daily_jobs():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / 'app' / 'chart_feed' / 'collector.py'
    text = src.read_text(encoding='utf-8')
    assert 'youzi_fund_daily' in text
    assert "id=f'youzi-fund-daily-{hour:02d}32'" in text
    assert 'await youzi_market.fund_daily(day, refresh=True)' in text


def test_normalize_realtime_daily_to_market_snapshot_shape():
    from app.youzi import service as ysvc
    rows = ysvc.normalize_realtime_daily([
        {'code': '688107', '名称': '安路科技', '最新价': 26.63, '涨跌幅': 4.93, '成交量': 48404,
         '成交额': 127274789.0, '昨收': 25.38, '开盘价': 25.7, '最高价': 26.91, '最低价': 25.42,
         '换手率': 1.21, '量比': 1.75, 'uptime': '2026-12-17 10:44:41'},
        {'code': 'bad', '最新价': 1},
        {'code': '000001', '名称': '平安银行', '最新价': '', 'updown': '', 'uptime': ''},
    ])
    assert len(rows) == 2 and rows[0]['dm'] == '688107' and rows[0]['src'] == 'youzi'
    assert rows[0]['p'] == 26.63 and rows[0]['pc'] == 4.93 and rows[0]['v'] == 48404
    assert rows[0]['t'] == '2026-12-17 10:44:41' and rows[0]['yc'] == 25.38
    assert rows[1]['p'] is None and rows[1]['t'] == ''


def test_youzi_auction_retries_until_upstream_publishes(tmp_path, monkeypatch):
    """09:26:20 上游还没发布（2026-12-17 实测 09:26:30 才出）：14 次间隔 15 秒重试到成功即止。"""
    from datetime import datetime
    from app.chart_feed.collector import Collector
    from app.chart_feed.store import ParquetStore
    from app.services.data_evidence import SH
    from app.youzi import service as yservice

    clock = lambda: datetime(2026, 12, 17, 9, 26, 20, tzinfo=SH)
    worker = Collector(store=ParquetStore(tmp_path / 'chart_bars'), clock=clock)
    monkeypatch.setattr(worker, '_elect', lambda: True)

    async def fake_calendar():
        return ['2026-12-17']
    monkeypatch.setattr(worker, '_calendar', fake_calendar)
    from app.services import market_session
    monkeypatch.setattr(market_session, 'session_state', lambda day, cal: {'state': 'open'})

    attempts, sleeps = [], []
    async def flaky(day, refresh=False):
        attempts.append(day)
        if len(attempts) < 3:
            return {'ok': False, 'reason': '暂无数据，稍等10秒再试', 'rows': []}
        return {'ok': True, 'status': 'ready', 'rows': [{'code': '600171'}]}
    monkeypatch.setattr(yservice, 'auction_snapshot', flaky)

    real_sleep = asyncio.sleep
    async def fake_sleep(seconds, *a, **k):
        sleeps.append(seconds)
        await real_sleep(0)
    monkeypatch.setattr(asyncio, 'sleep', fake_sleep)

    asyncio.run(worker.youzi_auction())
    assert len(attempts) == 3 and sleeps == [15, 15]


def test_collector_registers_youzi_sector_fund_and_fund_1min_jobs():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / 'app' / 'chart_feed' / 'collector.py'
    text = src.read_text(encoding='utf-8')
    assert 'youzi_sector_fund' in text and 'youzi_fund_1min' in text
    assert "id=f'youzi-sector-fund-{hour:02d}{minute:02d}'" in text
    assert "id=f'youzi-fund-1min-{hour:02d}{minute:02d}'" in text
    assert 'await youzi_market.sector_fund(kind, day, refresh=True)' in text
    assert 'await youzi_service.fund_1min(codes)' in text
    assert 'for attempt in range(1, 5):' in text
