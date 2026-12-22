"""Coverage acceptance treats a recovered feed differently from an uninterrupted one."""
import json
from datetime import datetime, timedelta
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
import watch_market_minutes as watch

START = datetime(2026, 12, 10, 13, 0, tzinfo=watch.SH)


def at(sec):
    return START + timedelta(seconds=sec)


def samples(offsets, values):
    return [dict(as_of=at(s).isoformat(), fresh_n=n) for s, n in zip(offsets, values)]


def test_recovery_keeps_first_threshold_and_records_drop():
    result = watch.window_verdict(samples([0,15,30], [5273,0,5247]), START, at(45), 15)
    assert result['sampling_complete'] and result['first_at_least_4500_at'] == at(0).isoformat()
    assert result['zero_at'] == result['below_4500_after_first_at'] == [at(15).isoformat()]
    assert result['any_observed_zero'] and result['dropped_after_first']
    assert not result['sustained_4500']


@pytest.mark.parametrize('seconds,missing', [([15,30],[0]), ([0,30],[15]), ([0,15],[30]), ([],[0,15,30])])
def test_late_start_internal_hole_and_early_end_fail(seconds, missing):
    result = watch.window_verdict(samples(seconds,[5000]*len(seconds)), START, at(45), 15)
    assert result['missing_slots'] == [at(sec).isoformat() for sec in missing]
    assert not result['sampling_complete'] and not result['sustained_4500']


def test_excessive_gap_or_unknown_fails_even_with_every_slot_occupied():
    jitter = watch.window_verdict(samples([0,29,30],[5000]*3), START, at(45), 15)
    assert jitter['observed_slots'] == 3 and jitter['largest_gap_seconds'] == 29
    assert not jitter['sustained_4500']
    unknown = watch.window_verdict(samples([0,15,30],[5000,None,5000]), START, at(45), 15)
    assert unknown['sampling_complete'] and unknown['unknown_at'] == [at(15).isoformat()]
    assert not unknown['sustained_4500'] and not unknown['any_observed_zero']


@pytest.mark.parametrize('problem', [None, 0, 4499])
def test_screen_disagreement_or_failed_crosscheck_prevents_positive_verdict(problem):
    rows = samples([0,15,30], [5000]*3)
    rows[0]['screen_check'] = dict(as_of=at(2).isoformat(), fresh_n=problem)
    result = watch.window_verdict(rows, START, at(45), 15)
    assert not result['sustained_4500']
    assert result['unknown_screen_checks'] == int(problem is None)
    assert result['any_observed_zero'] == (problem == 0)


def test_warehouse_streak_excludes_minutes_after_requested_window():
    rows = [dict(minute=at(s).isoformat(),valid_a_shares=5100) for s in (0,60,120)]
    assert watch.actual_window_streak(rows,START,at(180)) == rows
    assert watch.actual_window_streak(rows,START,at(179)) == []


@pytest.mark.parametrize('values,expected', [([5273,0,5247],False), ([5000,4500,5247],True)])
async def test_capture_resumes_real_report_shape_and_strict_exit(tmp_path, monkeypatch, values, expected):
    end=at(180)
    start=(datetime.now(watch.SH)-timedelta(days=1)).replace(hour=13,minute=0,second=0,microsecond=0)
    end=start+(end-START)
    rows=[dict(as_of=(start+timedelta(seconds=60*i)).isoformat(),fresh_n=n) for i,n in enumerate(values)]
    path=tmp_path/'下午开盘跟踪.json'
    path.write_text(json.dumps(dict(start=start.isoformat(),end=end.isoformat(),interval_seconds=60,samples=rows,
                                   screen_first_fresh=rows[0])))
    async def inspect(*_):
        return dict(minutes=[dict(minute=r['as_of'],valid_a_shares=5000) for r in rows])
    monkeypatch.setattr(watch,'inspect',inspect)
    assert await watch.capture(start,end,60,'http://unused',tmp_path) is expected
    result=json.loads(path.read_text())
    assert result['screen_reached_4500_once'] and result['samples']==rows
    assert result['window']['sustained_4500'] is expected
    assert json.loads((tmp_path/'实测.json').read_text())['afternoon']['passes_4500_screen'] is expected
