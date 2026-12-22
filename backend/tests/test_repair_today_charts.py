"""Local, synthetic tests: no gateway, database or production campaign."""
from datetime import datetime
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts import repair_today_charts as job
from app.services.data_evidence import SH

DAY = '2026-12-14'
CAL = ['2026-12-11','2026-12-14','2026-12-15']


def at(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=SH)


def campaign(tmp_path, day=DAY):
    out = tmp_path/'_today_repair'/day
    out.mkdir(parents=True)
    (out/'job.lock').write_text('')
    (out/'scope.json').write_text(json.dumps(dict(day=day,through='15:00',codes=['600198'])))
    return out


def test_resumable_requires_close_trade_day_and_original_campaign(tmp_path, monkeypatch):
    monkeypatch.setattr(job,'campaign_dir',lambda day: tmp_path/'_today_repair'/day)
    assert not job.resumable(DAY, at(DAY+'T16:00'), CAL)  # no campaign yet
    campaign(tmp_path)
    assert job.resumable(DAY, at(DAY+'T15:35'), CAL)
    assert job.resumable(DAY, at(DAY+'T23:50'), CAL)
    assert not job.resumable(DAY, at(DAY+'T15:34'), CAL)  # close jobs run first
    assert not job.resumable(DAY, at(DAY+'T10:00'), CAL)
    assert not job.resumable('2026-12-13', at('2026-12-13T16:00'), CAL)  # weekend
    assert not job.resumable(DAY, at('2026-12-15T16:00'), CAL)  # never cross-day
    assert not job.resumable('2026-12-16', at('2026-12-16T16:00'), CAL)  # unknown calendar


async def test_before_close_publishes_without_children(tmp_path, monkeypatch):
    monkeypatch.setattr(job,'campaign_dir',lambda day: tmp_path/'_today_repair'/day)
    monkeypatch.setattr(job,'HEALTH',tmp_path/'health')
    async def calendar():return CAL
    monkeypatch.setattr(job,'stored_calendar',calendar)
    def boom(*a,**k):raise AssertionError('must not spawn')
    monkeypatch.setattr(job,'run_child',boom)
    monkeypatch.setattr(job,'datetime',FakeClock(at(DAY+'T10:00')))
    body = await job.main(DAY)
    assert body['status']=='skipped' and body['results']==[]
    saved = json.loads((tmp_path/'health'/(DAY+'.json')).read_bytes())
    assert saved['status']=='skipped' and saved['day']==DAY


class FakeClock:
    """datetime stand-in pinned to a fixed instant for main()'s now()."""
    def __init__(self, instant):
        self.instant = instant
    def now(self, tz=None):
        return self.instant


async def test_resume_runs_both_adapters_with_original_scope(tmp_path, monkeypatch):
    campaign(tmp_path)
    monkeypatch.setattr(job,'campaign_dir',lambda day: tmp_path/'_today_repair'/day)
    monkeypatch.setattr(job,'HEALTH',tmp_path/'health')
    async def calendar():return CAL
    monkeypatch.setattr(job,'stored_calendar',calendar)
    seen=[]
    def fake(script,*args):
        seen.append((script,args))
        return dict(script=script,returncode=0,last='{}',error=None)
    monkeypatch.setattr(job,'run_child',fake)
    monkeypatch.setattr(job,'datetime',FakeClock(at(DAY+'T16:00')))
    body = await job.main(DAY)
    assert body['status']=='ran'
    assert seen==[('backfill_today_charts.py',('--day',DAY,'--resume-archive','--workers','4','--rpm','100')),
                  ('backfill_bj_chart_day.py',('--day',DAY))]
    saved = json.loads((tmp_path/'health'/(DAY+'.json')).read_bytes())
    assert saved['status']=='ran' and len(saved['results'])==2


def test_run_child_reports_failure_without_leaking(tmp_path, monkeypatch):
    script = tmp_path/'child.py'
    script.write_text('import sys\nprint("line1")\nprint("last summary")\nprint("ValueError",file=sys.stderr)\nsys.exit(1)\n')
    monkeypatch.setattr(job,'ROOT',tmp_path.parent)
    (tmp_path.parent/'scripts').mkdir(exist_ok=True)
    (tmp_path.parent/'scripts'/'child.py').write_text(script.read_text())
    result = job.run_child('child.py')
    assert result['returncode']==1 and result['last']=='last summary'
    assert result['error']=='ValueError' and 'line1' not in json.dumps(result)


def test_startable_only_after_close_without_campaign(tmp_path, monkeypatch):
    monkeypatch.setattr(job,'campaign_dir',lambda day: tmp_path/'_today_repair'/day)
    assert not job.startable(DAY, at(DAY+'T15:34'), CAL)  # close jobs first
    assert not job.startable(DAY, at(DAY+'T10:00'), CAL)
    assert job.startable(DAY, at(DAY+'T15:35'), CAL)
    assert job.startable(DAY, at(DAY+'T23:50'), CAL)
    assert not job.startable(DAY, at('2026-12-15T16:00'), CAL)  # never cross-day
    assert not job.startable('2026-12-13', at('2026-12-13T16:00'), CAL)  # weekend
    assert not job.startable('2026-12-16', at('2026-12-16T16:00'), CAL)  # unknown day
    campaign(tmp_path)  # an existing campaign is resumed, never recreated
    assert not job.startable(DAY, at(DAY+'T16:00'), CAL)
    assert job.resumable(DAY, at(DAY+'T16:00'), CAL)


async def test_no_campaign_starts_full_market_after_close(tmp_path, monkeypatch):
    monkeypatch.setattr(job,'campaign_dir',lambda day: tmp_path/'_today_repair'/day)
    monkeypatch.setattr(job,'HEALTH',tmp_path/'health')
    async def calendar():return CAL
    monkeypatch.setattr(job,'stored_calendar',calendar)
    seen=[]
    def fake(script,*args):
        seen.append((script,args))
        return dict(script=script,returncode=0,last='{}',error=None)
    monkeypatch.setattr(job,'run_child',fake)
    monkeypatch.setattr(job,'datetime',FakeClock(at(DAY+'T16:00')))
    body = await job.main(DAY)
    assert body['status']=='started'
    assert seen==[('backfill_today_charts.py',('--day',DAY,'--resume-archive','--workers','4','--rpm','100')),
                  ('backfill_bj_chart_day.py',('--day',DAY))]
    saved = json.loads((tmp_path/'health'/(DAY+'.json')).read_bytes())
    assert saved['status']=='started'
