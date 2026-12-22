"""Intraday funding uses day-bound, time-stamped packets, independent of UI clicks."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from test_datahub import postgres  # Runs in a private temporary PostgreSQL cluster.

from app.chart_feed.collector import Collector
from app.chart_feed import market_snapshots
from app.routers import youzi as router
from app.youzi import fund_collector as sweep, service as svc


DAY = '2026-12-21'
AT = datetime.fromisoformat(DAY+'T09:35:08+08:00')
POOL = [f'{i:06d}' for i in range(1, 25)]


def sample(c, t='09:35', day=DAY, net=0):
    return {'代码': c, '日期': day, '时间': day+' '+t, '主力净流入': net}


async def batch(path, params, **kwargs):
    assert path == svc.FUND_1MIN_PATH and kwargs['method']=='POST' and kwargs['attempts']==1
    return dict(ok=True, data=[sample(c) for c in params['codes'].split('|')])


@pytest.fixture
def feed(monkeypatch):
    monkeypatch.setattr(sweep, '_now', lambda: AT)
    monkeypatch.setattr(svc, 'datetime', SimpleNamespace(now=lambda tz: AT))
    monkeypatch.setattr(sweep, '_candidates', AsyncMock(return_value=([], POOL, [])))
    monkeypatch.setattr(sweep.shadow_store, 'load', lambda: (0, {}))
    monkeypatch.setattr(svc, 'call_retry', AsyncMock(side_effect=batch))
    monkeypatch.setattr(svc, '_write_fund_1min_archive', AsyncMock())
    return AsyncMock(return_value=[DAY])


async def test_relay_and_scheduler_only_two_posts_one_archive(feed):
    results = await asyncio.gather(sweep.collect(AT, feed), sweep.collect(AT, feed))
    assert {x['status'] for x in results} in ({'ready','busy'}, {'ready','claimed'})
    summary = next(x for x in results if x['status']=='ready')
    assert summary['requested']==summary['fresh']==summary['received']==24
    assert summary['archived'] and summary['batches']==2
    assert not sweep.latest_report(DAY, AT)['stale']
    assert sweep.latest_report(DAY, AT+timedelta(minutes=3))['stale']
    assert sweep.latest_report('2026-12-18', AT) is None
    assert [len(c.args[1]['codes'].split('|')) for c in svc.call_retry.await_args_list]==[20,4]
    assert (await sweep.collect(AT, feed))['status']=='claimed'
    svc._write_fund_1min_archive.assert_awaited_once()
    assert set(svc._write_fund_1min_archive.await_args.args[1])==set(POOL)


async def test_failure_and_stale_not_counted_fresh(feed):
    svc.call_retry.side_effect = [
        dict(ok=True, data=[sample(POOL[0], '09:30'), sample(POOL[1], day='2026-12-18'),
                            sample(POOL[2], '09:36'), sample(POOL[3], net=None),
                            sample(POOL[4], net=float('inf')), sample(POOL[5])]),
        dict(ok=False, code='http_429', msg='rate limit')]
    result = await sweep.collect(AT, feed)
    assert result['status']=='partial' and result['received']==2 and result['fresh']==1
    assert result['errors']==['http_429'] and result['archived']
    assert set(svc._write_fund_1min_archive.await_args.args[1])=={POOL[0], POOL[5]}
    assert (await sweep.collect(AT+timedelta(seconds=55),feed))['status']=='cooldown'


async def test_all_wrong_date_no_archive(feed):
    svc.call_retry.side_effect = [dict(ok=True,data=[sample(c,day='2026-12-18') for c in POOL])]*2
    result = await sweep.collect(AT,feed)
    assert result['status']=='failed' and result['fresh']==result['received']==0
    svc._write_fund_1min_archive.assert_not_awaited()


async def test_overflow_rotates_without_request_storm(feed, monkeypatch):
    sweep._candidates.return_value = ([], [f'{i:06d}' for i in range(60)], [])
    assert (await sweep.collect(AT,feed))['requested']==40
    monkeypatch.setattr(sweep, '_now', lambda: AT+timedelta(minutes=1))
    assert (await sweep.collect(sweep._now(),feed))['requested']==40
    assert svc.call_retry.await_count==4
    assert len(set('|'.join(c.args[1]['codes'] for c in svc.call_retry.await_args_list).split('|')))==60


async def test_overnight_positions_first_without_stealing_rotating_slots(feed, monkeypatch):
    signals = [f'{i:06d}' for i in range(60)]
    sweep._candidates.return_value = (['603926'], [*signals, '000000', 'bad'], [])
    ledger = dict(positions=[dict(code='000000', shares=100),
                             dict(code='000111', shares=100, closed_at=DAY),
                             dict(code='000222', shares=0)],
                  observer=dict(positions=[dict(code='600519', shares=100)]))
    monkeypatch.setattr(sweep.shadow_store, 'load', lambda: (2, {'ledger': ledger}))
    seen = set()
    for i in range(2):
        now = AT + timedelta(minutes=i)
        monkeypatch.setattr(sweep, '_now', lambda: now)
        result = await sweep.collect(now, feed)
        assert result['pool'] == 62 and result['priority'] == result['priority_fresh'] == 3
        assert result['requested'] == 40 and result['batches'] == 2
        assert result['cursor'] == 37*(i+1) % 59
        calls = svc.call_retry.await_args_list[-2:]
        codes = '|'.join(c.args[1]['codes'] for c in calls).split('|')
        assert codes[:3] == ['603926', '000000', '600519']
        assert len(set(codes)) == 40
        seen.update(codes)
    assert seen == set(signals) | {'603926','600519'}


async def test_held_only_and_shadow_unavailable_does_not_block_primary(feed, monkeypatch):
    sweep._candidates.return_value = (['603926'], [], [])
    def broken():
        raise RuntimeError('no shadow ledger')
    monkeypatch.setattr(sweep.shadow_store, 'load', broken)
    result = await sweep.collect(AT, feed)
    assert result['status'] == 'partial' and result['errors'] == ['shadow_RuntimeError']
    assert result['priority_fresh'] == result['requested'] == 1 and result['cursor'] == 0
    assert sweep.latest_report(DAY, AT)['stale']
    assert svc.call_retry.await_args.args[1]['codes'] == '603926'


async def test_funding_sql_reads_only_active_codes_across_signal_dates(postgres, monkeypatch):
    db = create_async_engine('postgresql+asyncpg:///postgres', connect_args={'host':postgres})
    monkeypatch.setattr(sweep, 'engine', db)
    try:
        async with db.begin() as conn:
            await conn.execute(text('CREATE TEMP TABLE wb_sim_account (id int, state jsonb)'))
            await conn.execute(text('CREATE TEMP TABLE wb_paper_signals (trade_date text, code text)'))
            await conn.execute(text('INSERT INTO wb_sim_account VALUES (1,CAST(:doc AS jsonb))'),
                               dict(doc="""{"positions":[{"code":"603926","shares":100},
                                   {"code":"600519","shares":0},{"code":"000001","shares":"bad"},
                                   {"code":"000002","shares":200,"closed_at":"done"}]}"""))
            await conn.execute(text("""INSERT INTO wb_paper_signals VALUES ('2026-12-18','603926'),
                ('2026-12-21','600198'), ('2026-12-21','600198')"""))
        assert await sweep._candidates(DAY, [DAY]) == (['603926'], ['600198'], [])
    finally:
        await db.dispose()


async def test_holiday_unknown_calendar_lunch_skip(feed):
    for at in (AT.replace(hour=12), AT.replace(hour=15), AT.replace(minute=30), AT-timedelta(days=1)):
        assert (await sweep.collect(at,feed))['status']=='closed'
    assert (await sweep.collect(AT,AsyncMock(return_value=[])))['status']=='closed'
    assert (await sweep.collect(AT,AsyncMock(return_value=['2026-12-18','2026-12-22'])))['status']=='closed'
    svc.call_retry.assert_not_awaited()


async def test_http_local_first_and_revalidate_stale(feed, monkeypatch):
    route = next(r.endpoint for r in router.router.routes if r.path.endswith('/fund-1min'))
    monkeypatch.setattr(router, 'datetime', svc.datetime)
    monkeypatch.setattr(router.panels,'deliver', AsyncMock(return_value={'status':'warming'}))
    row = dict(t=DAY+' 09:35', date=DAY, main=0)
    monkeypatch.setattr(svc, '_read_fund_1min_archive', AsyncMock(return_value={POOL[0]:[row]}))
    result = await route(POOL[0])
    assert result['as_of']==row['t'] and result['cached'] and not result['stale']
    router.panels.deliver.assert_not_awaited()
    row.update(t=DAY+' 09:31')
    result = await route(POOL[0])
    assert result['status']=='partial' and result['stale'] and result['refreshing']
    router.panels.deliver.assert_awaited_once()


async def test_flow_skips_prepublication_polls_while_mood_runs(feed):
    assert market_snapshots._flow_release_in(AT)==21892
    worker = SimpleNamespace(clock=lambda: AT, _elect=lambda: True, _calendar=feed,
                             snapshot_jobs=SimpleNamespace(run_intraday=AsyncMock()))
    await Collector.intraday_market_panel(worker, 'capital-flow')
    worker.snapshot_jobs.run_intraday.assert_not_awaited()
    await Collector.intraday_market_panel(worker, 'mood-snapshot')
    worker.snapshot_jobs.run_intraday.assert_awaited_once_with('mood-snapshot',feed)
    worker.clock = lambda: AT.replace(hour=15, minute=40)
    await Collector.intraday_market_panel(worker, 'capital-flow')
    worker.snapshot_jobs.run_intraday.assert_awaited_with('capital-flow',feed)


async def test_view_refresh_has_no_wire_side_effect_even_on_miss(feed, monkeypatch):
    route = next(r.endpoint for r in router.router.routes if r.path.endswith('/fund-1min'))
    monkeypatch.setattr(router, 'datetime', svc.datetime)
    monkeypatch.setattr(router.panels, 'deliver', AsyncMock(side_effect=AssertionError('no fetch')))
    series = {POOL[0]: [dict(t=DAY+' 09:31', date=DAY, main=0)]}
    monkeypatch.setattr(svc, '_read_fund_1min_archive', AsyncMock(side_effect=[series, {}]))
    stale = await route(POOL[0], local_only=True)
    assert stale['series'] and stale['stale'] and stale['status'] == 'partial'
    absent = await route(POOL[0], local_only=True)
    assert absent['status'] == 'missing' and absent['stale'] and absent['series'] == {}
    router.panels.deliver.assert_not_awaited()
    svc.call_retry.assert_not_awaited()


async def test_exit_watch_survives_weekend_and_preserves_held_priority(feed):
    feed.return_value = ['2026-12-16','2026-12-17','2026-12-18',DAY,'2026-12-22']
    sweep._candidates.return_value = (['600658'], [*POOL,'603926'], ['603926'])
    result = await sweep.collect(AT,feed)
    sweep._candidates.assert_awaited_once_with(DAY,['2026-12-17','2026-12-18',DAY])
    assert result['held']==result['held_fresh']==1
    assert result['recent_exits']==result['recent_exits_fresh']==1
    assert result['batches']==2 and result['pool']==26
    assert svc.call_retry.await_args_list[0].args[1]['codes'].startswith('600658|603926|')


async def test_new_exit_remains_in_watch_without_active_position(feed, monkeypatch):
    feed.return_value=['2026-12-18', DAY]
    sweep._candidates.return_value = ([], [], [])
    monkeypatch.setattr(sweep.shadow_store, 'load', lambda: (4, {'ledger': {'observer': {'orders': [
        dict(code='000555', side='sell', at='2026-12-18T10:00:00+08:00'),
        dict(code='000001', side='sell', at='2026-12-17T10:00:00+08:00'),
        dict(code='600198', side='buy', at=DAY+'T10:00:00+08:00')]}}}))
    result = await sweep.collect(AT,feed)
    assert result['recent_exits_fresh']==result['requested']==1
    assert svc.call_retry.await_args.args[1]['codes']=='000555'


async def test_spare_batch_recovers_timeout_without_reclaiming_or_double_count(feed):
    sweep._candidates.return_value = (['600658'], ['600658'], ['603926'])
    svc.call_retry.side_effect=[dict(ok=False, code='timeout',msg='timeout'),
        dict(ok=True,data=[sample('600658'),sample('603926')])]
    result=await sweep.collect(AT,feed)
    assert result['recoveries']==['timeout'] and result['status']=='ready'
    assert result['batches']==svc.call_retry.await_count==2
    assert result['requested']==result['fresh']==2
    assert result['archived'] and (await sweep.collect(AT,feed))['status']=='claimed'


async def test_priority_archive_before_second_post(feed):
    sweep._candidates.return_value = (['600658'], POOL, ['603926'])
    async def check_before_batch(path,params,**kwargs):
        if '600658' not in params['codes']:
            assert svc._write_fund_1min_archive.await_count==1
            assert '603926' in svc._write_fund_1min_archive.await_args.args[1]
        return await batch(path,params,**kwargs)
    svc.call_retry.side_effect=check_before_batch
    out=await sweep.collect(AT,feed)
    assert out['status']=='ready' and out['batches']==2
    assert len(svc._write_fund_1min_archive.await_args.args[1])==6


@pytest.mark.parametrize('code',['http_429','expired','invalid_key','access_denied'])
async def test_no_second_post_on_refusal(feed,code):
    sweep._candidates.return_value = (['600658'], [], [])
    svc.call_retry.return_value = dict(ok=False,code=code,msg='denied')
    svc.call_retry.side_effect=None
    result=await sweep.collect(AT,feed)
    assert result['status']=='failed' and result['errors']==[code]
    assert result['batches']==svc.call_retry.await_count==1
    assert (await sweep.collect(AT+timedelta(seconds=45),feed))['status']=='claimed'


async def test_recent_exit_projection_uses_trade_sessions_not_elapsed_hours(postgres, monkeypatch):
    db=create_async_engine('postgresql+asyncpg:///postgres', connect_args={'host':postgres})
    monkeypatch.setattr(sweep,'engine',db)
    try:
        async with db.begin() as c:
            await c.execute(text('CREATE TEMP TABLE wb_sim_account (id int, state jsonb)'))
            await c.execute(text('CREATE TEMP TABLE wb_paper_signals (trade_date text, code text)'))
            doc='''{"positions":[],"orders":[
                {"code":"600198","side":"sell","at":"2026-12-16T10:03:30+08:00"},
                {"code":"000555","side":"sell","at":"2026-12-17T10:02:00+08:00"},
                {"code":"000555","side":"sell","at":"2026-12-17T10:04:00+08:00"},
                {"code":"603926","side":"sell","at":"2026-12-18T13:31:06+08:00"},
                {"code":"600658","side":"buy","at":"2026-12-21T10:13:40+08:00"}]}'''
            await c.execute(text('INSERT INTO wb_sim_account VALUES (1,CAST(:doc AS jsonb))'), {'doc':doc})
        first=await sweep._candidates(DAY,['2026-12-17','2026-12-18',DAY])
        assert first==([],[],['603926','000555'])
        assert (await sweep._candidates('2026-12-22',['2026-12-18',DAY,'2026-12-22']))[2]==['603926']
    finally:
        await db.dispose()


async def test_delayed_second_batch_preserves_archive_and_minute_audit(feed):
    import json
    sweep._candidates.return_value = (['600658'], POOL, ['603926'])
    svc.call_retry.side_effect = [dict(ok=True,data=[sample('600658'),sample('603926')]), TimeoutError()]
    result = await sweep.collect(AT,feed)
    assert result['archived'] and result['status']=='partial'
    assert result['errors']==['timeout'] and result['batches']==2
    assert result['held_fresh']==result['recent_exits_fresh']==1
    svc._write_fund_1min_archive.assert_awaited_once()
    log = svc._health_dir(create=False)/f'youzi-fund-minute-{DAY}.jsonl'
    assert log.stat().st_mode & 0o077 == 0
    saved=json.loads(log.read_text())
    assert saved['source_times']=={'603926':DAY+' 09:35','600658':DAY+' 09:35'}
    assert len(saved['attempted'])==26
    assert not any(k in saved for k in ('orders','cash','shares','positions','key'))


async def test_no_spillover_retry_when_clock_crosses_minute(feed,monkeypatch):
    sweep._candidates.return_value = (['600658'], [], [])
    async def timeout(*args,**kwargs):
        monkeypatch.setattr(sweep,'_now',lambda: AT+timedelta(minutes=1))
        raise TimeoutError
    svc.call_retry.side_effect=timeout
    report=await sweep.collect(AT,feed)
    assert report['errors']==['timeout'] and report['batches']==1
    assert not report['archived'] and not report['recoveries']
