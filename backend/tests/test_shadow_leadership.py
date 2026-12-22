"""Frozen, fictitious closing pools. No quote source or account access."""
import json
from copy import deepcopy

import pytest

from app.shadow.leadership import identify, watch_starts

DAYS = ['2026-06-12','2026-06-15','2026-06-16','2026-06-17','2026-06-18']
CODE = '600011'


def seal(n, when='094000', industry='软件', height=1, **extra):
    row = dict(dm=f'600{n:03}', mc='样本'+str(n), hy=industry, fbt=when, lbt=when,
               lbc=height, zbc=0, cje=1200, p=10)
    row.update(extra)
    return row


def pools():
    return [(day, [seal(80+i, '100300', '通信')]) for i,day in enumerate(DAYS)]


def first():
    h = pools()
    h[1][1].append(seal(13))
    h[3][1].append(seal(14))
    h[4][1].extend([seal(12, '11:00:00'), seal(11, 93200), seal(16, '103200')])
    return h


def test_first_board_unique_early_stable_in_active_industry():
    h = first()
    frozen = deepcopy(h)
    r = identify(h)
    assert list(r) == [CODE]
    a = r[CODE]
    assert a['kind'] == '首板启动龙' and a['eligible']
    assert a['industry'] == '软件' and a['anchor_day'] == DAYS[-1]
    assert a['followers'] == 2 and a['follower_codes'] == ['600016','600012']
    assert a['active_days'] == [DAYS[1],DAYS[3],DAYS[4]]
    assert a['market_observation']['other_industries_later'] == 1
    assert a['evidence'][0]['rank'] == 1
    assert not watch_starts(h) and h == frozen and json.loads(json.dumps(r,allow_nan=False)) == r
    h[-1][1].reverse()
    assert identify(h) == r


def test_new_theme_only_watched_and_no_cross_sector_votes():
    h = pools()
    h[-1][1].extend([seal(11,'093100'),seal(14,'101000'),seal(15,'104000')])
    assert not identify(h)
    r = watch_starts(h)[CODE]
    assert r['kind'] == '首板待观察' and not r['eligible'] and r['followers'] == 2
    h[-1][1][-1]['hy'] = '化工'
    assert not watch_starts(h) and not identify(h)


@pytest.mark.parametrize('newcomers', [True,False])
def test_phase_leader_prior_expansion_and_repeated_lead_not_just_height(newcomers):
    h = pools()
    h[3][1].append(seal(11, '103000'))
    h[4][1].extend([seal(11,'101400',height=2),seal(15,'112900',height=5,cje=1e7)])
    if newcomers:
        h[4][1].append(seal(13,'144500'))
    else:
        h[3][1].append(seal(15,'111500',height=4))
    result = identify(h)
    assert set(result) == {CODE}
    a = result[CODE]
    assert a['kind'] == '板块阶段龙' and a['height'] == 2 and a['eligible']
    assert a['evidence'][0]['next_new'] == (['600013'] if newcomers else [])
    assert a['evidence'][0]['followers'] == ([] if newcomers else ['600015'])
    assert not watch_starts(h)
    # Earlier touch is not leadership if that stock reopened and only
    # resealed after all the apparent followers were already sealed.
    h[-1][1][1].update(zbc=2,lbt='145900')
    assert not identify(h)


def test_height_alone_and_ambiguous_ordering_never_promote():
    h = first()
    h[-1][1][2].update(lbc=8,cje=1e12)
    assert not identify(h)
    h[3][1].append(seal(11,'093000',height=7))
    h[-1][1].append(seal(18,'093200'))
    assert not identify(h)


@pytest.mark.parametrize('change', [
    dict(fbt='09:23:00'),dict(lbt='12:05:00'),dict(lbt='09:31:59'),dict(fbt=None),
    dict(fbt='09:75:12'),dict(lbt='15:00:02'),dict(fbt='10:01:00',lbt='10:01:00'),
    dict(cje=0),dict(zbc=None),dict(zbc=1,lbt='095100'),dict(p='nan'),
    dict(trade_date='2026-06-19'),dict(hy='未知'),
])
def test_first_board_rejects_missing_or_conflicting_evidence(change):
    h = first()
    h[4][1][2].update(change)
    assert not identify(h) and not watch_starts(h)


def test_cannot_promote_runner_up_by_discarding_unordered_records():
    for bad in (seal(9,None),seal(11,'094500'),seal(9,'093200')):
        h = first()
        h[4][1].append(bad)
        assert not identify(h) and not watch_starts(h)
    h = first()
    h[1][1].append(seal(11,'100000',industry='化工'))
    assert not identify(h) and not watch_starts(h)


def test_no_inference_across_partial_or_nonchronological_sessions():
    h = first()
    assert not identify(h[1:])
    assert not identify(list(reversed(h)))
    assert not identify([h[1],*h[1:]])
    assert not identify([(DAYS[0],[]),*h[1:]])
    assert not identify([('2026-06-13',h[0][1]),*h[1:]])
