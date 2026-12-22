import asyncio
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import rolling_continuous as job
from scripts.rolling_coverage import Coverage, LM, YZ, quotes

DAY = '2026-12-21'
AT = datetime.fromisoformat(DAY+'T10:15:00+08:00')
ROSTER = [str(600000+i) for i in range(5590)]


def tick(code, at=AT, **other):
    return dict(dict(dm=code, t=at.isoformat(), p=5, pc=0, v=240), **other)


def test_coverage_rejects_invalid_and_does_not_count_non_equities():
    rows = [tick('600000'),tick('600000',AT-timedelta(seconds=30)),tick('600001',v=0),
            tick('600002',pc=None),tick('600003',AT-timedelta(seconds=121)),tick('600004',p=0),
            tick('600005',AT+timedelta(seconds=1)),tick('600006',t=''),tick('510500')]
    assert quotes(rows,AT,set(ROSTER)) == {'600000':AT}


@pytest.mark.parametrize('source',[LM,YZ])
def test_one_good_whole_market_stops_rolling_on_both_sources(source):
    cov = Coverage(ROSTER)
    cov.receipts[source] = AT,dict.fromkeys(ROSTER[:5575], AT)
    cov.checked = AT
    cov.decide(AT, ROSTER[:26])
    assert cov.stats['combined_n'] == 5575 and cov.stats['mode'] == 'full_covered'
    assert not cov.due(AT,[],None)
    cov.decide(AT, ROSTER[-20:])
    assert cov.stats['mode'] == 'focus_gap' and cov.limit == 2
    assert cov.targets(AT,ROSTER[-20:],iter(()),{},20) == ROSTER[-15:]
    assert not cov.due(AT, [AT-timedelta(seconds=22)], AT-timedelta(seconds=22))


def test_union_deduplicated_outage_targets_missing_only_and_throttles_after_restart():
    cov = Coverage(ROSTER)
    cov.checked = AT
    cov.receipts = {LM:(AT,dict.fromkeys(ROSTER[:3500], AT)),YZ:(AT,dict.fromkeys(ROSTER[2000:5100], AT))}
    cov.decide(AT, [])
    assert cov.stats['combined_n']==5100 and not cov.limit
    cov.receipts.pop(YZ)
    cov.decide(AT, ROSTER[-10:])
    assert cov.limit==12 and cov.stats['mode']=='market_gap'
    plan = job.base.batch_plan(DAY, ROSTER, [])
    focus = ROSTER[:5]+ROSTER[-10:]
    assert cov.targets(AT,focus,plan,{},20)==ROSTER[-10:]
    remaining = cov.targets(AT,focus,plan,dict.fromkeys(focus, AT),20)
    assert remaining and not (set(remaining) & (cov.covered|set(focus)))
    recent = [AT-timedelta(seconds=59-i) for i in range(12)]
    assert not cov.due(AT,recent,recent[-1])
    assert cov.due(AT+timedelta(seconds=1),recent,recent[-1])
    assert not cov.due(AT,[],AT-timedelta(seconds=4))


def test_opening_grace_expiry_and_failed_local_probe():
    cov = Coverage(ROSTER)
    for h,m in [(9,30),(13,0)]:
        cov.checked = AT.replace(hour=h,minute=m)
        cov.decide(cov.checked,[])
        assert cov.stats['mode']=='awaiting_full' and not cov.limit
    cov.receipts[YZ] = AT,dict.fromkeys(ROSTER, AT-timedelta(seconds=120))
    cov.checked = AT
    cov.decide(AT+timedelta(seconds=1), [])
    assert cov.stats['combined_n']==0 and cov.limit==12
    cov.error = 'TimeoutError'
    cov.decide(AT, [])
    assert cov.stats['mode']=='local_check_unavailable' and not cov.limit


@pytest.mark.parametrize('situation',['covered','local_error','reserve','gap'])
async def test_real_worker_admission_without_remote_io(tmp_path,monkeypatch,situation):
    monkeypatch.setenv('GUANMAI_ROLLING_ROOT',str(tmp_path))
    at = AT
    monkeypatch.setattr(job.base,'now',lambda:at)
    async def sleep(_seconds):
        nonlocal at
        at=at.replace(hour=11,minute=30)
    monkeypatch.setattr(asyncio,'sleep',sleep)
    with closing(job.Tape(DAY)) as tape:
        run=job.Continuous(DAY, ROSTER, ROSTER[:2],tmp_path,tape)
        async def refresh(_engine,when):
            if situation=='local_error':
                raise TimeoutError
            run.coverage.checked = when
            n = 5575 if situation=='covered' else 1
            run.coverage.receipts[YZ] = when,dict.fromkeys(ROSTER[:n],when)
        monkeypatch.setattr(run.coverage,'refresh',refresh)
        used=120 if situation=='reserve' else 30
        monkeypatch.setattr(job.base.liangmai._attempt_budget,'capacity',
                            lambda _at:dict(available=180-used,total_used=used))
        async def send(_api, params, on_attempt, **kwargs):
            assert params==dict(stock_codes=ROSTER[1]) and kwargs['priority']=='rolling'
            on_attempt()
            run.halt=True
            return dict(ok=True,data=[tick(ROSTER[1],yc=5)])
        wire=AsyncMock(side_effect=send)
        monkeypatch.setattr(job.base.liangmai,'chart_request',wire)
        archive=AsyncMock()
        monkeypatch.setattr(job.base.viewed_quote,'archive',archive)
        await asyncio.wait_for(run.collect(),timeout=3)
        assert wire.await_count==archive.await_count==run.started==int(situation=='gap')
        assert run.reserve_skips==int(situation=='reserve')


def test_day_halt_neither_quote_nor_target():
    cov = Coverage(ROSTER)
    cov.receipts[YZ] = AT,dict.fromkeys(ROSTER[:-1], AT)
    cov.checked = AT
    cov.halted = {ROSTER[-1]}
    cov.decide(AT,ROSTER[-2:])
    assert cov.stats['combined_n']==5589 and cov.stats['suspended_n']==1
    assert cov.stats['focus_gap_n']==0 and not cov.due(AT,[],None)
    cov.halted.clear()
    cov.decide(AT,ROSTER[-2:])
    assert cov.stats['focus_gap_n']==1
