from datetime import datetime,timedelta
import pytest

from tools.replay_sampling_timing import replay,opening_scenario,SH


def row(i,duration,delay=0,quality='ok'):
    first=datetime(2026,12,11,9,30+i,20,tzinfo=SH)
    return dict(first_attempt_at=first.isoformat(),last_attempt_at=(first+timedelta(seconds=delay)).isoformat(),
                observed_at=(first+timedelta(seconds=duration)).isoformat(),standby=str(int(delay>0)),
                quality=quality,evidence_id=i)


def test_late_recovery_uses_elapsed_budget():
    rows=[row(0,62,32,'failed'),row(1,55,32)]
    assert opening_scenario(rows,True)['initial_cooldowns']==1
    assert opening_scenario(rows)['retained']==1
    result=replay(rows)
    assert result['counts']['ok_within_budget']==1
    assert result['counts']['failed_within_budget']==0


def test_replay_rejects_duplicate_and_impossible_timelines():
    with pytest.raises(ValueError):
        replay([row(0,2),row(0,2)])
    with pytest.raises(ValueError):
        replay([row(0,3,4)])
