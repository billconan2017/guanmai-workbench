"""No vendor, PG, real stock receipts or production daily warehouse needed."""
import importlib.util
import json
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.chart_feed import listing_dates, local_daily
from app.services import daily_warehouse as daily, history_repair


spec = importlib.util.spec_from_file_location(
    'nightly_ipo_test', Path(__file__).resolve().parents[2] / 'scripts/backfill_local_history.py')
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

DAYS = ['2025-12-10', '2025-12-11']
CODE = '001246'
KEY = (history_repair.DAILY, *DAYS, CODE)
STAMP = '2025-12-12T16:00:00+08:00'


@pytest.fixture
def receipts(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, 'ROOT', tmp_path)
    monkeypatch.setattr(listing_dates, 'listed_at', lambda _: None)
    monkeypatch.setattr(daily, '_traded', AsyncMock(return_value=False))
    monkeypatch.setattr(daily, 'universe', AsyncMock(return_value={
        'sessions':DAYS, 'stocks':[dict(code=CODE, full_code=CODE+'.SZ')]}))
    monkeypatch.setattr(cli, 'record_exhausted', AsyncMock())
    data = {
        'kline_vip_history': {'ok':False, 'code':500},
        'kline_history': {'ok':False, 'code':'500'},
        'basic_stock_instrument': dict(ok=True, data=dict(ii=CODE, ei='SZ', od='新股'),
                                       _meta=dict(fetchedAt=STAMP)),
        'basic_ipo_calendar': dict(ok=True, data=[dict(zqdm=CODE, sgrq=DAYS[0], zqjkrq='2025-12-15', ssrq=None)],
                                   _meta=dict(fetchedAt=DAYS[-1]+'T10:00:00+08:00')),
    }
    calls = []

    async def fetch(api, params, **_):
        calls.append(api)
        if api == 'basic_stock_instrument':
            assert params == {'full_code': CODE+'.SZ'}
        return data[api]

    monkeypatch.setattr(daily.liangmai, 'call', fetch)
    return data, calls


async def test_retry_500_does_not_manufacture_a_bar_or_backdate_the_receipt(receipts):
    _, calls = receipts
    result = (await daily.collect_batch(*DAYS,[CODE],retry=True))['items'][0]
    assert calls == ['kline_vip_history','kline_history','basic_stock_instrument','basic_ipo_calendar']
    assert result['status'] == 'not_applicable' and result['pre_listing'] == DAYS
    assert result['present'] == 0 and result['missing'] == []
    assert result['listing_check']['instrument_at'] == STAMP
    assert result['listing_check']['calendar_at'] == DAYS[-1]+'T10:00:00+08:00'
    assert result['gateway_error'] == {'api':'kline_history','code':'500'}
    assert daily.read_series(CODE,'2025-12-12') is None
    version, meta = local_daily._unified(CODE, '2025-12-12')
    assert version is None and not meta['pre_listing'] and meta['pending_listing']==set(DAYS)
    assert (await daily.collect_batch(*DAYS,[CODE]))['items'][0]['status']=='not_applicable'
    assert len(calls)==4
    assert daily.reuse_cached(CODE,*DAYS,DAYS)
    reused = daily.status(*DAYS)['items'][0]['detail']
    assert reused['listing_check']==result['listing_check']
    assert reused['gateway_error']==result['gateway_error']


@pytest.mark.parametrize('fault', ['wrong_code','wrong_exchange','not_new','missing_time','future',
                                    'payment_today','not_subscribed','ipo_mismatch','already_listed',
                                    'duplicate','ipo_price','minute','window','rate','timeout'])
async def test_mismatched_or_missing_proof_keeps_gateway_failure(receipts, fault):
    data,calls = receipts
    stock = data['basic_stock_instrument']['data']
    offering = data['basic_ipo_calendar']['data'][0]
    if fault == 'wrong_code': stock['ii']='002468'
    if fault == 'wrong_exchange': stock['ei']='SH'
    if fault == 'not_new': stock['od']='20251210'
    if fault == 'missing_time': data['basic_stock_instrument'].pop('_meta')
    if fault == 'future': data['basic_ipo_calendar']['_meta']['fetchedAt']='2999-01-02T12:00:00+08:00'
    if fault == 'payment_today': offering['zqjkrq']=DAYS[-1]
    if fault == 'not_subscribed': offering['sgrq']='2025-12-12'
    if fault == 'ipo_mismatch': offering['zqdm']='002468'
    if fault == 'already_listed': offering['ssrq']=DAYS[0]
    if fault == 'duplicate': data['basic_ipo_calendar']['data'].append(dict(offering))
    if fault == 'ipo_price': offering['zxj']=10
    if fault == 'minute': daily._traded.return_value=True
    if fault == 'window':
        with closing(daily.connect()) as conn, conn:
            conn.execute('INSERT INTO series_windows(code,payload) VALUES (?,?)',
                         (CODE,json.dumps([{'t':DAYS[1],'c':10}])))
    if fault == 'rate': data['kline_vip_history']['code']=429
    if fault == 'timeout': data['kline_history']['code']='504'
    got = (await daily.collect_batch(*DAYS,[CODE],retry=True))['items'][0]
    assert got['status']=='error' and got['missing']==DAYS
    if fault in ('rate','timeout','window'):
        assert 'basic_stock_instrument' not in calls


@pytest.mark.parametrize('budget, traded, expected, requests', [
    (True, False, 'not_applicable', 3),
    (True, True, 'exhausted_transport', 3),
    (False, False, 'exhausted_transport', 1),
])
async def test_night_terminal_retry_checks_ipo_once_only_with_budget(
        receipts,tmp_path,budget,traded,expected,requests):
    _,calls = receipts
    daily._traded.return_value=traded
    with closing(daily.connect()) as wh, closing(cli.journal(tmp_path/'progress.sqlite3')) as jobs:
        cli.note(jobs, KEY,'retry',2,reason='gateway 500')
        args = (jobs,wh,tmp_path,DAYS,KEY,daily.liangmai.call)
        got = await cli.run_one(*args,managed=True,refetch=True,allow_ipo=budget)
        assert got == (expected,requests)
        assert await cli.run_one(*args,managed=True,refetch=True) == ('skipped',0)
        assert len(calls) == requests
        assert cli.record_exhausted.await_count == int(expected!='not_applicable')
        assert not wh.execute('SELECT 1 FROM series').fetchone()
        row = jobs.execute('SELECT status,attempts,rows FROM jobs').fetchone()
        assert tuple(row)==('not_applicable' if expected=='not_applicable' else 'exhausted',3,0)


async def test_exhausted_is_local_only_unless_targeted_and_never_reissues_a_kline(receipts,tmp_path):
    data,calls = receipts
    data['basic_stock_instrument']['data']['od']='20200101'
    with closing(daily.connect()) as wh, closing(cli.journal(tmp_path/'progress.sqlite3')) as jobs:
        cli.note(jobs,KEY,'exhausted',3,reason='gateway 500')
        args = (jobs,wh,tmp_path,DAYS,KEY,daily.liangmai.call)
        assert await cli.run_one(*args,managed=True,refetch=True)==('skipped',0)
        assert await cli.run_one(*args,managed=True,retry=True)==('no_local_receipt',0)
        assert await cli.run_one(*args,managed=True,refetch=True,verify_exhausted_ipo=True)==('skipped',1)
        assert calls==['basic_stock_instrument']
        assert jobs.execute('SELECT status FROM jobs').fetchone()[0]=='exhausted'
