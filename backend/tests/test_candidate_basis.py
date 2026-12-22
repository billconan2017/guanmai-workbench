"""Auction coverage is not strategy admission. Only use the previous close's evidence."""
from datetime import datetime

import pytest

from app.services import candidate_basis as cb

SOURCE = '2026-12-11'
TARGET = '2026-12-14'


def stamp(day, hm):
    return datetime.fromisoformat(f'{day}T{hm}+08:00')


@pytest.fixture
def basis(monkeypatch):
    # 24 admitted names -> first 20 in obs, next 4 in pick. The 6 remaining
    # pick slots are previous-session signals. Hot includes names outside the strategy.
    selected = [dict(code=str(600000+i), name=f'选股{i}', reasons=['涨停池', '强势池'],
                     industry='软件', price=10, amount=100000000) for i in range(24)]
    hot = [str(300000+i) for i in range(20)]
    signals = [dict(code=str(2000+i).zfill(6), name=f'前日{i}', strategy='hot_auction_v1',
                    created_at=stamp(SOURCE, '09:26')) for i in range(6)]
    codes = [r['code'] for r in selected]
    groups = dict(obs=codes[:20], pick=codes[20:] + [r['code'] for r in signals], hot=hot)
    frozen = stamp(SOURCE, '17:31')
    source = dict(api='stockpool_limit_up', status='ready', rows=20, name='涨停池',
                  fetched_at=stamp(SOURCE, '17:30').isoformat())
    lhb = dict(api='lhb_daily', status='empty', name='龙虎榜', rows=0,
               fetched_at=stamp(SOURCE, '17:30').isoformat())
    batch = dict(created_at=frozen, payload=dict(
        hot_codes=codes+hot, rows=selected, observation=dict(rows=selected, decisions=[
            dict(code=hot[0], reason='不在普通沪深主板范围')]),
        window=dict(buy_date=TARGET, signal_date=SOURCE), sources=[source, lhb]))
    receipts = [dict(**source, payload=[dict(dm=c, mc='热点'+c, hy='行业') for c in hot]),
                dict(api='lhb_daily', status='ready', fetched_at=stamp(SOURCE, '22:00'),
                     payload=[dict(dm=hot[0], mc='不可用的未来记录')])]
    ref = dict(calendar=[SOURCE, TARGET], now=stamp('2026-12-13', '10:00'), batch=batch,
               receipts=receipts, signals=signals, poll=None, groups=groups, previous=SOURCE)

    async def calendar():
        return ref['calendar']

    async def read(target, previous, cutoff, now):
        assert target == TARGET and previous == SOURCE
        assert cutoff <= stamp(TARGET, '09:15') and cutoff <= now
        return ref['batch'], ref['signals'], ref['receipts'], ref['poll']

    async def universe(target):
        assert target == TARGET
        assert not ref['poll'], '已采名单不允许重算'
        return [], ref['groups'], {'previous_date': ref['previous']}

    monkeypatch.setattr(cb, '_now', lambda: ref['now'])
    monkeypatch.setattr(cb.market_session, 'stored_calendar', calendar)
    monkeypatch.setattr(cb, '_read', read)
    monkeypatch.setattr(cb.auction_poll, 'frozen_universe', universe)
    return ref


async def test_preview_strategy_is_not_the_auction_list(basis):
    report = await cb.candidate_basis(TARGET)
    assert report['phase'] == 'preview' and report['status'] == 'ready'
    assert report['total'] == 50 and report['strategy_count'] == 24
    assert report['groups'] == basis['groups']
    assert report['source_day'] == SOURCE and report['source_at'] == stamp(SOURCE, '17:31').isoformat()
    assert [r['strategy_rank'] for r in report['strategy_items']] == list(range(1, 25))
    first, selected, last = report['items'][0], report['items'][20], report['items'][-1]
    assert first['reason'] == '涨停池' and not first['strategy_selected']
    assert first['strategy_reason'] == '不在普通沪深主板范围'
    assert selected['reason'] == '涨停池 + 强势池' and selected['strategy_selected']
    assert last['origin'] == 'prior_signal' and not last['strategy_selected']
    assert last['source_at'] == stamp(SOURCE, '09:26').isoformat()
    assert sum(r['strategy_selected'] for r in report['items'] if r['group'] == 'pick') == 4
    assert all('龙虎榜' not in row['reasons'] for row in report['items'])


async def test_demo_reconstruction_and_archived_group_are_distinct(basis):
    basis['now'] = stamp(TARGET, '11:00')
    assert (await cb.candidate_basis(TARGET))['phase'] == 'reconstructed'
    groups = {**basis['groups'], 'hot': list(reversed(basis['groups']['hot']))}
    basis['poll'] = dict(groups=groups, codes=sum(groups.values(), []),
                         started_at=stamp(TARGET, '09:15'), provenance={'previous_date': SOURCE})
    recorded = await cb.candidate_basis(TARGET)
    assert recorded['phase'] == 'recorded' and recorded['items'][0]['code'] == groups['hot'][0]
    basis['poll']['provenance']['previous_date'] = '2026-12-10'
    assert (await cb.candidate_basis(TARGET))['status'] == 'missing'


async def test_missing_sources_leave_gaps_without_substituting_late_refresh(basis):
    basis['receipts'][0]['fetched_at'] = stamp(SOURCE, '22:00')
    basis['signals'][-1]['created_at'] = stamp(TARGET, '11:00')
    report = await cb.candidate_basis(TARGET)
    assert report['status'] == 'partial' and report['total'] == 49
    assert not report['items'][0]['reasons']
    assert basis['signals'][-1]['code'] not in report['groups']['pick']
    assert report['gaps']


async def test_absent_or_wrong_close_does_not_fall_back_to_older_review(basis):
    basis['previous'] = '2026-12-10'
    assert (await cb.candidate_basis(TARGET))['status'] == 'missing'
    basis['previous'] = SOURCE
    basis['batch']['created_at'] = stamp(TARGET, '09:30')
    assert not (await cb.candidate_basis(TARGET))['items']
    basis['batch'] = None
    assert not (await cb.candidate_basis(TARGET))['items']


async def test_exchange_calendar_handles_weekend_holiday_and_unknown(basis):
    assert (await cb.candidate_basis('2026-12-13'))['status'] == 'closed'
    basis['calendar'] = ['2026-09-30', '2026-10-09']
    assert (await cb.candidate_basis('2026-10-01'))['status'] == 'closed'
    basis['calendar'] = []
    assert (await cb.candidate_basis(TARGET))['status'] == 'calendar_unknown'
