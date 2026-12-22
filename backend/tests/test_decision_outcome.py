"""Pure decision-outcome derivation: same-day evidence only, no rewrites."""
import json
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from fastapi.encoders import jsonable_encoder

from app.services import decision_outcome as do
from app.services import execution_desk as desk
from app.services.dynamic_entry import STRATEGY as DYNAMIC

SH = ZoneInfo('Asia/Shanghai')
DAY = '2026-12-11'


def at(hm, day=DAY):
    return datetime.fromisoformat(f'{day}T{hm}').replace(tzinfo=SH)


def test_window_boundaries_use_shanghai_time():
    assert do.window_closed_for(DAY, at('11:29:59')) is False
    assert do.window_closed_for(DAY, at('11:30:00')) is True
    assert do.window_closed_for(DAY, at('09:40:00', '2026-12-12')) is True
    assert do.window_closed_for(DAY, at('09:00:00', '2026-12-10')) is False
    assert do.in_entry_window(at('09:35:00')) and do.in_entry_window(at('11:29:59'))
    assert not do.in_entry_window(at('09:34:59')) and not do.in_entry_window(at('11:30:00'))
    # A UTC instant maps to Shanghai before comparing.
    utc = datetime.fromisoformat('2026-12-11T03:30:00+00:00')
    assert do.window_closed_for(DAY, utc) is True


def test_classify_state_mapping():
    assert do.classify_state('bought') == 'unknown'  # requires a matched order
    assert do.classify_state('risk') == 'blocked'
    for state in ('filtered', 'rejected', 'missed', 'not_entered'):
        assert do.classify_state(state) == 'other'
    assert do.classify_state('waiting', closed=False) == 'pending'
    assert do.classify_state('pre', closed=False) == 'pending'
    assert do.classify_state('waiting', 'missing_bars', closed=True) == 'data_gap'
    assert do.classify_state('waiting', 'not_strong', closed=True) == 'setup'
    assert do.classify_state('expired', 'missing_bars', terminal=True) == 'data_gap'
    assert do.classify_state('expired', 'not_strong', terminal=True) == 'setup'
    # Missing evidence is never a judged failure.
    assert do.classify_state('waiting', None, closed=True) == 'unknown'
    assert do.classify_state('expired', None, terminal=True) == 'unknown'
    assert do.classify_state('expired', 'verification', terminal=True) == 'unknown'
    assert do.classify_state('confirmed', closed=False) == 'pending'
    assert do.classify_state('confirmed', closed=True) == 'other'


def test_real_same_day_buy_wins_over_everything():
    orders = [{'side': 'buy', 'signal_id': 7, 'at': f'{DAY}T10:05:00+08:00', 'reason': '已按当前可核验报价模拟买入'}]
    out = do.derive(DAY, 7, now=at('14:00:00'), orders=orders,
                    gates={'7': {'state': 'expired', 'issue': 'missing_bars', 'terminal_at': f'{DAY}T10:00:00+08:00', 'reason': 'x'}},
                    day_decision={'state': 'risk', 'reason': 'y', 'at': f'{DAY}T11:31:00+08:00'})
    assert out == dict(kind='bought', reason='已按当前可核验报价模拟买入', closed=True,
                       recorded_state='bought', as_of=f'{DAY}T10:05:00+08:00')


def test_cross_day_orders_gates_and_decisions_never_leak():
    other = '2026-12-10'
    orders = [{'side': 'buy', 'signal_id': 7, 'at': f'{other}T10:05:00+08:00'}]
    gates = {'7': {'state': 'expired', 'issue': 'missing_bars', 'terminal_at': f'{other}T10:00:00+08:00'}}
    stale = {'state': 'waiting', 'signal_issue': 'not_strong', 'reason': '昨日判定', 'at': f'{other}T11:29:00+08:00'}
    out = do.derive(DAY, 7, now=at('10:00:00'), orders=orders, gates=gates, day_decision=stale)
    assert out['kind'] == 'pending' and out['recorded_state'] == 'waiting'
    assert out['reason'] != '昨日判定'
    # After the close, the stale row still cannot supply a verdict.
    out = do.derive(DAY, 7, now=at('14:00:00'), orders=orders, gates=gates, day_decision=stale)
    assert out['kind'] == 'unknown'
    # A sell order or another signal's buy never counts.
    assert do.derive(DAY, 7, now=at('14:00:00'),
                     orders=[{'side': 'sell', 'signal_id': 7, 'at': f'{DAY}T10:00:00+08:00'},
                             {'side': 'buy', 'signal_id': 8, 'at': f'{DAY}T10:00:00+08:00'}],
                     day_decision={'state': 'waiting', 'at': f'{DAY}T11:31:00+08:00'})['kind'] == 'unknown'


def test_open_window_waiting_stays_pending_even_with_issue():
    decision = {'state': 'waiting', 'signal_issue': 'missing_bars', 'reason': '当前5分钟线缺少有效采样或成交量基准',
                'at': f'{DAY}T10:20:00+08:00'}
    out = do.derive(DAY, 7, now=at('10:21:00'), day_decision=decision)
    assert out['kind'] == 'pending' and out['closed'] is False
    assert out['recorded_state'] == 'waiting' and out['reason'] == decision['reason']
    assert out['as_of'] == decision['at']


def test_recorded_terminal_gate_is_replayed_verbatim():
    gates = {'7': {'state': 'expired', 'issue': 'missing_bars', 'reason': '截至10:00仍无可判数据（缺 09:40,09:41 采样分钟），当日终止观察',
                   'terminal_at': f'{DAY}T10:00:03+08:00', 'missing_bars': ['09:40', '09:41']}}
    out = do.derive(DAY, 7, now=at('10:05:00'), gates=gates,
                    day_decision={'state': 'waiting', 'reason': 'later row', 'at': f'{DAY}T10:04:00+08:00'})
    assert out['kind'] == 'data_gap' and out['closed'] is True
    assert out['recorded_state'] == 'expired' and out['as_of'] == gates['7']['terminal_at']
    assert out['reason'] == gates['7']['reason']


def test_close_summary_without_issue_uses_last_valid_window_audit():
    summary = {'state': 'waiting', 'window_closed': True, 'reason': '当前5分钟线缺少有效采样或成交量基准',
               'asof': f'{DAY}T14:59:45+08:00'}
    audit = [
        {'asof': f'{DAY}T11:29:02+08:00', 'decisions': [
            {'signal_id': 7, 'state': 'waiting', 'signal_issue': 'missing_bars', 'reason': '当前5分钟线缺少有效采样或成交量基准'},
            {'signal_id': 8, 'state': 'waiting', 'signal_issue': 'not_strong', 'reason': '等待早盘转强形态'}]},
        {'asof': f'{DAY}T11:27:55+08:00', 'decisions': [
            {'signal_id': 7, 'state': 'waiting', 'signal_issue': 'not_strong', 'reason': 'older round'}]},
    ]
    out7 = do.derive(DAY, 7, now=at('14:59:45'), day_decision=summary, audit_decisions=audit)
    assert out7['kind'] == 'data_gap' and out7['as_of'] == f'{DAY}T11:29:02+08:00'
    assert out7['reason'] == '当前5分钟线缺少有效采样或成交量基准' and out7['recorded_state'] == 'waiting'
    out8 = do.derive(DAY, 8, now=at('14:59:45'), day_decision=summary, audit_decisions=audit)
    assert out8['kind'] == 'setup' and out8['as_of'] == f'{DAY}T11:29:02+08:00'
    # A signal absent from every window round stays unknown, never a failure.
    out9 = do.derive(DAY, 9, now=at('14:59:45'), day_decision=summary, audit_decisions=audit)
    assert out9['kind'] == 'unknown'


def test_audit_rounds_outside_window_or_day_are_ignored():
    summary = {'state': 'waiting', 'window_closed': True, 'asof': f'{DAY}T14:59:45+08:00'}
    bad = [
        {'asof': f'{DAY}T11:30:00+08:00', 'decisions': [{'signal_id': 7, 'state': 'expired', 'signal_issue': 'not_strong'}]},
        {'asof': f'{DAY}T09:34:59+08:00', 'decisions': [{'signal_id': 7, 'state': 'waiting', 'signal_issue': 'missing_bars'}]},
        {'asof': '2026-12-10T11:29:00+08:00', 'decisions': [{'signal_id': 7, 'state': 'waiting', 'signal_issue': 'missing_bars'}]},
    ]
    out = do.derive(DAY, 7, now=at('14:59:45'), day_decision=summary, audit_decisions=bad)
    assert out['kind'] == 'unknown'


def test_risk_and_explicit_rejections_keep_original_reason():
    risk = {'state': 'risk', 'reason': '账户亏损阈值触发，暂停新增', 'window_closed': True,
            'at': f'{DAY}T11:31:00+08:00'}
    out = do.derive(DAY, 7, now=at('14:00:00'), day_decision=risk)
    assert out['kind'] == 'blocked' and out['reason'] == risk['reason'] and out['closed'] is True
    filt = {'state': 'filtered', 'reason': '当前价偏离确认K线超过1%', 'at': f'{DAY}T10:10:00+08:00'}
    assert do.derive(DAY, 7, now=at('10:11:00'), day_decision=filt)['kind'] == 'other'


def test_derive_is_pure_and_json_serializable():
    decision = {'state': 'waiting', 'signal_issue': 'missing_bars', 'at': f'{DAY}T11:29:00+08:00', 'reason': 'r'}
    snapshot = json.dumps(decision, sort_keys=True)
    out = do.derive(DAY, 7, now=at('12:00:00'), day_decision=decision)
    assert json.dumps(decision, sort_keys=True) == snapshot
    assert set(out) == {'kind', 'reason', 'closed', 'recorded_state', 'as_of'}
    assert out['kind'] in do.KINDS
    jsonable_encoder(out)


class _Result:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._scalar


class _Conn:
    def __init__(self, script):
        self.script = script
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, params))
        for marker, result in self.script:
            if marker in sql:
                return result
        return _Result()


class _Engine:
    def __init__(self, script):
        self.conn = _Conn(script)

    def connect(self):
        return self.conn


def _signal(sid, code):
    return {'id': sid, 'code': code, 'name': f'股{sid}', 'strategy': DYNAMIC, 'trade_date': DAY,
            'created_at': at('09:27:00'), 'result': None,
            'evidence': {'origin': 'prospective', 'version': 'cash-morning-v2',
                         'row': {'score': 1, 'auction_pct': 1.0}}}


def _clock(hm):
    class Clock:
        @classmethod
        def now(cls, tz=None):
            return at(hm)
    return Clock


@pytest.fixture
def desk_env(monkeypatch):
    from app.services import market_session
    monkeypatch.setattr(market_session, 'status', AsyncMock(return_value={'is_trade_day': True}))
    monkeypatch.setattr(market_session, 'stored_calendar', AsyncMock(return_value=[DAY]))
    signals = [_signal(1, '600001'), _signal(2, '600002'), _signal(3, '600003')]
    account_day = {'asof': f'{DAY}T14:59:45+08:00', 'confirmed': 0, 'buys': 0, 'decisions': [
        {'signal_id': 1, 'state': 'waiting', 'window_closed': True, 'reason': '当前5分钟线缺少有效采样或成交量基准'},
        {'signal_id': 2, 'state': 'waiting', 'window_closed': True, 'reason': '等待早盘转强形态'},
        {'signal_id': 3, 'state': 'risk', 'window_closed': True, 'reason': '账户亏损阈值触发，暂停新增'}]}
    account_state = {'rules': {'version': 'cash-morning-v2'}, 'orders': [], 'gates': {}}
    audit_rows = [{'asof': f'{DAY}T11:29:02+08:00', 'decisions': [
        {'signal_id': 1, 'state': 'waiting', 'signal_issue': 'missing_bars', 'reason': '当前5分钟线缺少有效采样或成交量基准'},
        {'signal_id': 2, 'state': 'waiting', 'signal_issue': 'not_strong', 'reason': '等待早盘转强形态'}]}]
    script = [
        ('FROM wb_paper_signals', _Result(rows=signals)),
        ('FROM wb_sim_account', _Result(scalar=account_state)),
        ('FROM wb_sim_days', _Result(scalar=account_day)),
        ('FROM wb_sim_audit', _Result(rows=audit_rows)),
    ]
    engine = _Engine(script)
    monkeypatch.setattr(desk, 'engine', engine)
    return engine, account_state, account_day


async def test_report_adds_outcomes_and_keeps_legacy_fields(desk_env, monkeypatch):
    engine, account_state, account_day = desk_env
    monkeypatch.setattr(desk, 'datetime', _clock('14:59:45'))
    report = await desk.report(DAY)
    items = {i['id']: i for i in report['items']}
    assert items[1]['decision_outcome']['kind'] == 'data_gap'
    assert items[2]['decision_outcome']['kind'] == 'setup'
    assert items[3]['decision_outcome']['kind'] == 'blocked'
    assert items[1]['decision_outcome']['as_of'] == f'{DAY}T11:29:02+08:00'
    # Legacy fields untouched: original recorded state and reason survive.
    assert items[1]['state'] == 'waiting' and items[1]['reason'] == '当前5分钟线缺少有效采样或成交量基准'
    assert items[3]['state'] == 'risk'
    assert report['counts']['waiting'] == 2 and report['counts']['risk'] == 1
    # Audit read is bounded to the target day and the in-window slice.
    audit_calls = [(sql, p) for sql, p in engine.conn.calls if 'wb_sim_audit' in sql]
    assert len(audit_calls) == 1
    sql, params = audit_calls[0]
    assert params['day'] == DAY and params['keys'] == ['1', '2', '3']
    assert "substring(payload->>'asof',12,5)>='09:35'" in sql
    assert "substring(payload->>'asof',12,5)<'11:30'" in sql
    assert 'LIMIT' in sql
    jsonable_encoder(report)


async def test_report_open_window_keeps_pending_and_skips_audit(desk_env, monkeypatch):
    engine, account_state, account_day = desk_env
    account_day['decisions'] = [
        {'signal_id': 1, 'state': 'waiting', 'signal_issue': 'missing_bars', 'reason': '当前5分钟线缺少有效采样或成交量基准', 'at': f'{DAY}T10:20:00+08:00'},
        {'signal_id': 2, 'state': 'waiting', 'reason': '等待早盘转强形态', 'at': f'{DAY}T10:20:00+08:00'},
        {'signal_id': 3, 'state': 'waiting', 'reason': '等待本轮早盘核验', 'at': f'{DAY}T10:20:00+08:00'}]
    monkeypatch.setattr(desk, 'datetime', _clock('10:21:00'))
    report = await desk.report(DAY)
    assert all(i['decision_outcome']['kind'] == 'pending' for i in report['items'])
    assert all(i['decision_outcome']['closed'] is False for i in report['items'])
    assert not any('wb_sim_audit' in sql for sql, _ in engine.conn.calls)


async def test_report_buy_order_wins_and_history_not_rewritten(desk_env, monkeypatch):
    engine, account_state, account_day = desk_env
    account_state['orders'] = [{'side': 'buy', 'signal_id': 2, 'at': f'{DAY}T10:05:00+08:00', 'reason': '已按当前可核验报价模拟买入'}]
    monkeypatch.setattr(desk, 'datetime', _clock('14:59:45'))
    report = await desk.report(DAY)
    items = {i['id']: i for i in report['items']}
    assert items[2]['state'] == 'bought'
    assert items[2]['decision_outcome']['kind'] == 'bought'
    assert items[2]['decision_outcome']['as_of'] == f'{DAY}T10:05:00+08:00'
    assert items[1]['decision_outcome']['kind'] == 'data_gap'


async def test_load_window_audit_bounded_query():
    rows = [{'asof': f'{DAY}T11:29:02+08:00', 'decisions': [{'signal_id': 1}]}]
    engine = _Engine([('FROM wb_sim_audit', _Result(rows=rows))])
    async with engine.connect() as c:
        out = await desk.load_window_audit(c, DAY, [1, 2])
    assert out == rows
    sql, params = engine.conn.calls[0]
    assert params['day'] == DAY and params['keys'] == ['1', '2'] and params['limit'] == 240
    assert 'ORDER BY id DESC' in sql
    async with engine.connect() as c:
        assert await desk.load_window_audit(c, DAY, []) == []


def test_unmatched_or_future_buy_never_proves_a_fill():
    out = do.derive(DAY, 7, now=at('10:00:00'), day_decision={'state':'bought'},
                    orders=[{'side':'buy', 'at':f'{DAY}T10:03:00+08:00', 'signal_id':7}])
    assert out['kind'] == 'unknown' and '买单' in out['reason']


def test_blocked_summary_keeps_real_last_in_window_time_not_close_time():
    audit = [{'asof': f'{DAY}T{hm}+08:00', 'decisions': [
        {'signal_id': 7, 'state':'risk', 'reason': hm}]} for hm in ('09:42:00', '11:29:02', '11:30:00')]
    out = do.derive(DAY, 7, now=at('15:00:00'), day_decision={'state':'risk','window_closed': True},
                    summary_at=f'{DAY}T14:59:45+08:00', audit_decisions=audit)
    assert out['kind'] == 'blocked' and out['reason'] == '11:29:02'
    assert out['as_of'] == f'{DAY}T11:29:02+08:00'
