"""THS is a reference-only batch. Keep the network and meter isolated in every test."""
from datetime import datetime
import json
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import rolling_fallback as mod

NOW = datetime.fromisoformat('2026-12-21T09:45:01+08:00')
MS = int(NOW.timestamp() * 1000)
ROW = dict(ticker='600519', thscode='600519.SH', last_price=1516.44,
           price_change_ratio_pct=2.02099, prev_price=1486.4,
           volume=3347004, turnover=5044426000, ignored='secret-sentinel')
CODES = ['600519']


def ok(items=None, **fields):
    data = dict(timestamp=MS, item=[ROW] if items is None else items)
    return httpx.Response(200, json=dict(code=0, data={**data, **fields}, message='secret-sentinel'))


@pytest.fixture()
def wire(monkeypatch, tmp_path):
    replies, sent = [], []

    def get(client, url, *, params, headers):
        assert client.follow_redirects is False and client.trust_env is False
        assert url == 'https://fuyao.aicubes.cn/api/a-share/prices/snapshot'
        assert headers == {'X-api-key': 'secret-sentinel'}
        assert set(params) == {'thscodes'}
        sent.append(params['thscodes'])
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(mod, '_now', lambda: NOW)
    monkeypatch.setattr(mod, '_archived_calendar', lambda: (('2026-12-21',), {2026}))
    monkeypatch.setenv('GUANMAI_FUYAO_ROOT', str(tmp_path))
    monkeypatch.setattr(mod.fuyao, '_credential', lambda: 'secret-sentinel')
    monkeypatch.setattr(mod.httpx.Client, 'get', get)
    return replies, sent


def test_order_units_meter_and_single_symbol_never_fresh(wire, tmp_path):
    replies, sent = wire
    replies.append(ok())
    result = mod.sample(['600519', '600519'], NOW)
    assert sent == ['600519.SH'] and result['requests'] == 1
    assert result['status'] == 'ready' and result['reason'] == 'batch_time_only'
    assert result['items'] == [dict(code='600519', price=1516.44, volume_shares=3347004,
                                    amount_yuan=5044426000, pct=2.02099, source_at=None)]
    assert result['batch_at'] == result['received_at'] == NOW.isoformat()
    assert not result['fresh_eligible'] and not result['execution_eligible']
    log = (tmp_path/'quota.json').read_text()
    assert json.loads(log)['calls'] == {'rolling_snapshot': 1}
    assert 'secret-sentinel' not in log + json.dumps(result, allow_nan=False)


def test_drop_ambiguous_and_unrequested_symbols(wire):
    replies, sent = wire
    second = dict(ROW, ticker='920097', thscode='920097.BJ')
    replies.append(ok([ROW, second, second, dict(ROW, ticker='000001', thscode='000001.SZ')]))
    result = mod.sample(['920097', '600519'], NOW)
    assert sent == ['920097.BJ,600519.SH']
    assert result['status'] == 'partial'
    assert [r['code'] for r in result['items']] == CODES


@pytest.mark.parametrize('codes', [[], ['000001.SH'], ['bad'], ['000001']*21, [12345], ['00１２３４']])
def test_bad_codes_consume_no_quota(wire, codes):
    assert mod.sample(codes, NOW)['reason'] == 'invalid_codes'
    assert not wire[1]


@pytest.mark.parametrize('clock', [NOW.replace(tzinfo=None), NOW.replace(hour=0), NOW.replace(hour=12),
                                  NOW.replace(hour=15), NOW.replace(day=18)])
def test_preopen_lunch_close_wrong_day_do_not_probe(wire, clock):
    assert not mod.sample(CODES, clock)['requests'] and not wire[1]


def test_unknown_or_nontrading_weekday_is_not_a_trading_session(wire, monkeypatch):
    monkeypatch.setattr(mod, '_archived_calendar', lambda: ((), {2026}))
    assert mod.sample(CODES, NOW)['reason'] == 'outside_session'
    assert not wire[1]


@pytest.mark.parametrize('change', [
    dict(timestamp=None), dict(timestamp=MS - 86400000), dict(timestamp=MS + 1),
    dict(timestamp=MS - 120001), dict(trade_date='20261218'), dict(date_ms=MS),
])
def test_wrong_stale_or_future_batch_is_not_partially_used(wire, change):
    wire[0].append(ok(**change))
    result = mod.sample(CODES, NOW)
    assert result['requests'] == 1 and result['status']=='missing' and not result['items']


@pytest.mark.parametrize('change', [
    dict(trade_date='2026-12-18'), dict(thscode='600519.SZ'), dict(ticker='920097'),
    dict(prev_price=123), dict(last_price=True), dict(volume=0), dict(turnover=None),
    dict(price_change_ratio_pct='secret-sentinel'),
])
def test_reject_invalid_rows_without_repeating_payload(wire, change):
    wire[0].append(ok([dict(ROW, **change)]))
    result = mod.sample(CODES, NOW)
    assert not result['items'] and result['status']=='missing'
    assert 'secret-sentinel' not in json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('response,expected', [
    (httpx.Response(302, headers={'Location':'https://invalid.test/secret-sentinel'}),'http_error'),
    (httpx.Response(200,json={'code':False,'data':{'timestamp':MS,'item':[ROW]}}),'provider_rejected'),
    (httpx.Response(200,json={'code':4001,'message':'rate_limited secret-sentinel'}),'rate_limited'),
    (httpx.Response(429,json={'message':'daily_limited secret-sentinel'}),'daily_limited'),
    (httpx.ReadTimeout('secret-sentinel'),'timeout'),
    (httpx.Response(200,text='secret-sentinel'),'transport_or_payload'),
])
def test_handle_failures_once_and_safely(wire,response,expected):
    replies,sent=wire
    replies.append(response)
    result = mod.sample(CODES,NOW)
    assert len(sent)==1 and result['reason']==expected and result['status']=='missing'
    assert 'secret-sentinel' not in json.dumps(result)
    if expected=='daily_limited':
        assert mod.sample(CODES,NOW)['requests']==0 and len(sent)==1


def test_configuration_exception_is_never_returned(monkeypatch,wire):
    def fail():
        raise mod.fuyao.ReferenceUnavailable('secret-sentinel')
    monkeypatch.setattr(mod.fuyao,'_credential',fail)
    result=mod.sample(CODES,NOW)
    assert 'secret-sentinel' not in json.dumps(result)
    assert result['requests']==0 and not wire[1]
