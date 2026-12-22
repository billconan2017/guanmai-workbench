"""Synthetic Beijing 5m repair. Real temporary parquet, no external I/O."""
from datetime import datetime
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import backfill_bj_chart_day as job

DAY = '2026-12-14'
CODE = '920212'


def at(hm):
    return datetime.fromisoformat(DAY+'T'+hm).replace(tzinfo=job.today.SH)


def row(hm, **extra):
    return dict(t=at(hm).isoformat(), o=10, h=11, l=9, c=10, v=1, a=1000, sf=0, pc=10) | extra


class Pace:
    async def wait(self):
        pass

    def pause(self, seconds):
        self.delay = seconds


def test_grid_limits():
    assert job.parse_args(['--day', DAY]).rpm == 10
    with pytest.raises(SystemExit):
        job.parse_args(['--day', DAY, '--rpm', '11'])
    for clock, through, calendar in [(at('09:32'), None, [DAY]), (at('15:01'), '13:03', [DAY]),
                                     (at('10:00'), None, []), (at('23:59').replace(day=15), None, [DAY])]:
        with pytest.raises(ValueError):
            job.target(DAY, through, clock, calendar)
    assert job.target(DAY, '15:00', at('12:59'), [DAY]) == job.GRID[:24]
    assert len(job.target(DAY, None, at('17:00'), [DAY])) == 48
    assert job.params(CODE, DAY, ['11:30','13:05'])['lt'] == 2


async def test_restrict_saved_scope(tmp_path, monkeypatch):
    async def directory(day):
        return day, {CODE, '600198', '920351'}
    monkeypatch.setattr(job.today, 'dated_directory', directory)
    data = dict(day=DAY, codes=[CODE,'600198'], skipped=[CODE])
    path = tmp_path/'scope.json'
    job.atomic(path, data)
    assert await job.scope(tmp_path, DAY, []) == [CODE]
    with pytest.raises(ValueError):
        await job.scope(tmp_path, DAY, ['920351'])
    for bad in [dict(skipped=['600198']), dict(day='2026-12-11'), dict(codes=[CODE, '920001'])]:
        job.atomic(path, data | bad)
        with pytest.raises(ValueError):
            await job.scope(tmp_path, DAY, [])


def test_verify_wire_metadata_and_conflicting_bars():
    good = row('09:35', full_code=CODE+'.BJ', cq='n', interval='5')
    bad = [row('09:40', **change) for change in [
        dict(full_code=CODE+'.SH'), dict(code='920351'), dict(cq='q'), dict(interval=1),
        dict(adjustment='h'), dict(trade_date='20261211'), dict(sf=1), dict(t='2026-12-11 09:40:00')]]
    rows = [good, good, *bad, row('09:45'), row('09:45', c=11), row('09:50'), row('09:37')]
    batch = job.decode(rows, CODE, DAY, job.GRID, at('09:47'))
    assert batch.frequency == '5m'
    assert [(r['time'],r['source']) for r in batch.rows] == [(DAY+' 09:35:00',job.API)]
    wrong = dict(items=[good], full_code='920351.BJ')
    assert not job.decode(wrong, CODE, DAY, job.GRID, at('09:47')).rows


async def test_incremental_then_close_restart(tmp_path, monkeypatch):
    store = job.today.ParquetStore(tmp_path)
    output = tmp_path/'audit'
    clock = at('10:22')
    monkeypatch.setattr(job.today, 'now', lambda: clock)
    calls = []
    async def fetch(api, wire, *, timeout, on_attempt):
        assert api == 'market_bj_kline' and job.today.history_lane.get() == 'historical'
        calls.append(wire)
        return dict(ok=True, data=[row(s, c=10 if len(calls)==1 else 11) for s in job.GRID
                                   if s!='09:40' or len(calls)>1], _meta={'remoteCalls':1})
    monkeypatch.setattr(job.today.liangmai, 'chart_request', fetch)
    async def sweep():
        return await job.run(store, DAY, job.target(DAY,None,clock,[DAY]), [CODE], Pace(), output)
    initial = await sweep()
    assert calls == [dict(full_code='920212.BJ',interval='5',cq='n',st='20261214093000',et='20261214102000',lt=10)]
    assert initial['added'] == 9 and initial['missing'] == {CODE:['09:40']}
    assert (await sweep())['added'] == 1
    assert calls[-1]['st'].endswith('093500') and calls[-1]['lt'] == 1
    assert (await sweep())['confirmed_remote_calls'] == 0
    clock = at('15:01')
    end = await sweep()
    assert calls[-1]['st'].endswith('102000') and calls[-1]['et'].endswith('150000')
    assert calls[-1]['lt'] == 38 and end['added'] == 38
    assert (await sweep())['complete'] == 1 and len(calls) == 3
    assert json.loads((output/'checkpoint.json').read_bytes())['state'] == 'complete'
    assert not store.read_frequency(CODE,DAY,'1m')
    rows = store.read_frequency(CODE,DAY,'5m')
    assert len(rows) == 48 and rows[0]['close'] == 10 and rows[1]['close'] == 11
    assert all(r['source'] == job.API for r in rows)


async def test_failed_request_keeps_gaps_and_midnight_rejects(tmp_path, monkeypatch):
    store = job.today.ParquetStore(tmp_path)
    pace = Pace()
    clock = at('15:01')
    monkeypatch.setattr(job.today,'now',lambda:clock)
    async def rejected(*args, **kwargs):
        return dict(ok=False, code=429, _meta={'retryAfterSeconds':22})
    monkeypatch.setattr(job.today.liangmai, 'chart_request', rejected)
    report = await job.one(store, CODE, DAY, job.GRID, pace)
    assert report['result'] == '429' and report['missing'] == job.GRID and pace.delay == 22
    async def late(*args, **kwargs):
        nonlocal clock
        clock = clock.replace(day=15)
        return dict(ok=True, data=[row('09:35')])
    monkeypatch.setattr(job.today.liangmai, 'chart_request', late)
    with pytest.raises(RuntimeError):
        await job.one(store, CODE, DAY, job.GRID, pace)
    assert not store.read_frequency(CODE, DAY, '5m')


async def test_interruption_resumes_on_disk_even_if_prior_result_was_partial(tmp_path, monkeypatch):
    store = job.today.ParquetStore(tmp_path)
    output = tmp_path/'audit'
    monkeypatch.setattr(job.today, 'now', lambda: at('10:00'))
    codes = [CODE,'920351','920112']
    calls = []

    async def fetch(api, wire, **kwargs):
        calls.append(wire['full_code'])
        if len(calls) == 2:
            raise InterruptedError()
        data = [row('09:35')] if len(calls) == 1 else [row('09:35'),row('09:40')]
        return dict(ok=True, data=data, _meta={'remoteCalls':1})

    monkeypatch.setattr(job.today.liangmai, 'chart_request', fetch)
    async def restart():
        return await job.run(store, DAY, job.GRID[:2], codes, Pace(), output)

    with pytest.raises(InterruptedError):
        await restart()
    report = json.loads((output/'checkpoint.json').read_bytes())
    assert report['last'] == CODE and report['state'] == 'running'
    assert report['missing'] == {CODE:['09:40']}
    assert (await restart())['added'] == 5
    assert calls == ['920212.BJ','920351.BJ','920351.BJ','920112.BJ','920212.BJ']
    assert (await restart())['confirmed_remote_calls'] == 0
    assert len(calls) == 5
