import json
from datetime import datetime

import pytest

from app.services import session_watch as watch


def at(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=watch.SH)


def test_market_readiness_filters_duplicate_untraded_stale_and_future_quotes():
    now = at("2026-12-14T09:47")
    q = dict(t="2026-12-14 09:45:00", p=4, v=30, pc=0, code="000555")
    assert watch.recent_codes([q, q, dict(q, code='000001', v=0), dict(q, code='000002', p=0),
        dict(q, code='000003', pc='nan'), dict(q, code='000004', t="2026-12-11 09:47:00"),
        dict(q, code='000005', t="2026-12-14 09:44:59"),
        dict(q, code='000006', t="2026-12-14 09:47:01")], now) == 1


def test_persistent_timer_resumes_previous_day_only_for_history():
    days = ["2026-09-30", "2026-10-09", "2026-10-12"]
    for stamp in ["2026-10-10T02:00", "2026-10-12T04:00"]:
        assert watch.job_day("history-backfill",at(stamp),days) == "2026-10-09"
        assert watch.job_day("close-minutes",at(stamp),days) is None
    assert watch.job_day("preopen-check",at("2026-10-01T09:05"),days) is None
    assert watch.job_day("history-backfill",at("2026-10-12T08:01"),days) is None
    assert watch.job_day("preopen-check",at("2026-10-12T09:05"),days) == "2026-10-12"
    with pytest.raises(RuntimeError):
        watch.job_day("history-backfill",at("2026-10-13T18:45"),days)


def test_preopen_must_be_successful_for_today_and_expected_previous_session(tmp_path,monkeypatch):
    monkeypatch.setattr(watch,'HEALTH',tmp_path)
    key = ("2026-12-14","2026-12-11")
    assert watch.preopen(*key) == 'missing'
    for day,prev,ok,expected in [('2026-12-11','2026-12-10',True,'outdated'),
                                (key[0],'2026-12-13',True,'outdated'),(*key,False,'failed'),(*key,True,'ready')]:
        (tmp_path/'preopen.json').write_text(json.dumps(dict(day=day,previous=prev,ok=ok)))
        assert watch.preopen(*key) == expected


def test_trading_times_exclude_lunch_and_close():
    assert all(watch.is_live_check(t) for t in ['09:47','11:20','13:15','14:38'])
    assert not any(watch.is_live_check(t) for t in ['09:10','11:30','12:15','13:00','15:00'])


def test_panel_age_uses_the_source_not_the_last_poll(tmp_path):
    day = '2026-12-14'
    base = tmp_path/day/'intraday'
    (base/'1015').mkdir(parents=True)
    now = at(day+'T10:16')
    def panel(time):
        return dict(slot='1015',status='partial',at=time,finished_at=now.isoformat())
    panels = {'capital-flow': panel(day+'T09:48:00+08:00'),
              'mood-snapshot': panel(day+'T10:15:00+08:00'),
              'intraday-monitor':panel('2026-12-11T10:15:00+08:00')}
    (base/'latest.json').write_text(json.dumps(panels))
    for name in panels:
        (base/'1015'/(name+'.parquet')).touch()
    result=watch.panel_receipts(day,now,tmp_path)
    assert result['capital-flow']['status']=='stale'
    assert result['mood-snapshot']['status']=='partial'
    assert result['intraday-monitor']['status']=='missing'
    (base/'1015'/'mood-snapshot.parquet').unlink()
    assert watch.panel_receipts(day,now,tmp_path)['mood-snapshot']['status']=='missing'
