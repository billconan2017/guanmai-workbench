"""Only synthetic data. No requests, database connections or production files."""
from datetime import datetime
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[2])] + sys.path):
    from scripts import paper_compare as pc


DAY = '2025-03-05'
ENV = dict(day='2025-03-04')
STAMP = DAY+'T15:01:01+08:00'
END = DAY+'T15:00:00+08:00'
NOW = datetime(2025, 3, 5, 15, 10, tzinfo=pc.SH)


def accounts():
    main = dict(ready=True, quality_day=DAY, rules={'initial_cash': 10000},
                positions=[], orders=[], ledger_selfcheck={'passed': True},
                last_tick=DAY+'T14:59:07+08:00', equity=10100, cash=10100)
    main['days'] = [dict(day=DAY, asof=main['last_tick'], positions=0, buys=0, sells=0,
                         daily_pnl=0, cash=10100, equity=10100, market_value=0, stale_codes=[])]
    shadow = dict(simulation=True, gate={'status':'passed'},
                  report=dict(initial_cash=10000, settled=True, day=DAY, asof=STAMP,
                              positions=[dict(code='000001', name='甲', shares=100, mark=11,
                                              mark_at=END, buy_day='2025-03-04')],
                              stale_codes=[], orders=[], daily_pnl=100, equity=10300,
                              market_value=1100, cash=9200))
    return main, shadow


def test_cross_day_and_flat_close_have_different_bases(tmp_path):
    main, shadow = accounts()
    out = pc.build(NOW, main, shadow, ENV, [])
    assert out['status'] == 'ready'
    assert out['main']['settled'] and out['main']['daily_pct'] == 0
    assert out['shadow']['opening_equity'] == 10200 and out['shadow']['daily_pct'] == 0.9804
    assert out['shadow']['positions'][0]['buy_day'] == '2025-03-04'
    assert out['difference'] == dict(daily_pnl=100, daily_pct=0.9804, cumulative_pnl=200, return_pct=2)
    pc.save(tmp_path, out)
    for f in ('1510.json', 'latest.json'):
        p = tmp_path/DAY/f
        assert p.stat().st_mode & 0o777 == 0o600 and json.loads(p.read_text()) == out
    assert len(list((tmp_path/DAY).iterdir())) == 2


@pytest.mark.parametrize('problem', ['stale', 'settlement', 'quote', 'missing_pnl', 'day',
                                      'cash', 'no_orders', 'gate', 'mixed_period'])
def test_missing_evidence_never_means_no_profit(problem):
    main, shadow = accounts()
    report = shadow['report']
    if problem == 'stale':
        report['stale_codes'] = ['000001']
    if problem == 'settlement':
        report['settled'] = False
    if problem == 'quote':
        report['positions'][0]['mark_at'] = DAY+' 14:59:59'
    if problem == 'missing_pnl':
        report.pop('daily_pnl')
    if problem == 'day':
        report['day'] = '2025-03-04'
    if problem == 'cash':
        report['cash'] += 20
    if problem == 'no_orders':
        report['orders'] = None
    if problem == 'gate':
        shadow['gate'] = {'status':'failed'}
    if problem == 'mixed_period':
        report['initial_cash'] = 20000
    out = pc.build(NOW, main, shadow, ENV, [])
    assert out['status'] == 'partial' and out['difference'] is None
    assert out['shadow']['daily_pnl'] is None and out['main']['daily_pnl'] == 0


def test_primary_requires_closing_mark_proof_and_actual_execution():
    main, shadow = accounts()
    main.update(cash=9100, positions=[dict(code='000111', shares=100, mark=10, mark_at=END)])
    main['orders'] = [dict(side='buy', code='000111', signal_id=7, shares=100, price=10,
                           at=DAY+' 09:45:00', reason='回踩通过')]
    main['days'][0].update(status='收盘估值已核对', asof=STAMP, positions=1, buys=1, cash=9100,
                           market_value=1000, decisions=[dict(signal_id=8,
                           decision_outcome=dict(kind='data_gap', reason='分钟缺失'))])
    assert pc.build(NOW, main, shadow, ENV, [])['main']['daily_pnl'] is None
    main['positions'][0]['session_mark'] = dict(session='15:00', day=DAY, price=10, quote_at=END, bar_at=END)
    candidates = [dict(id=7, code='000111', name='甲'), dict(id=8, code='000222', name='乙')]
    out = pc.build(NOW, main, shadow, ENV, candidates)
    assert out['main']['settled']
    assert [c['reason'] for c in out['main']['candidates']] == ['回踩通过','分钟缺失']
    assert [c['state'] for c in out['main']['candidates']] == ['已买入','缺证']


def test_early_flat_snapshot_is_not_close():
    main, shadow = accounts()
    main['last_tick'] = main['days'][0]['asof'] = DAY+' 11:29:52'
    assert pc.build(NOW, main, shadow, ENV, [])['main']['daily_pnl'] is None


def test_mid_session_estimates_and_staleness():
    main, shadow = accounts()
    current = NOW.replace(hour=10, minute=20)
    main['days'][0]['asof'] = DAY+' 10:19:50'
    report = shadow['report']
    report.update(asof=DAY+' 10:19:56', settled=False)
    report['positions'][0]['mark_at'] = DAY+' 10:19:17'
    result = pc.build(current, main, shadow, ENV, [])
    assert result['status'] == 'ready' and result['main']['status'] == 'live'
    assert result['main']['trading'] == '无成交' and result['shadow']['daily_pnl'] == 100
    report['positions'][0]['mark_at'] = DAY+' 10:15:00'
    assert pc.build(current, main, shadow, ENV, [])['difference'] is None


@pytest.mark.asyncio
async def test_closed_or_unknown_calendar_never_attempts_accounts(monkeypatch):
    from app.services import market_session

    async def fake_calendar():
        return []
    monkeypatch.setattr(market_session, 'stored_calendar', fake_calendar)
    monkeypatch.setattr(pc, '_get', lambda *_: pytest.fail('unexpected request'))
    monkeypatch.setattr(market_session, 'session_state', lambda *_: dict(state='closed'))
    assert (await pc.collect())['status'] == 'closed'
    monkeypatch.setattr(market_session, 'session_state', lambda *_: dict(state='unknown', is_trade_day=False))
    with pytest.raises(pc.Incomplete):
        await pc.collect()
