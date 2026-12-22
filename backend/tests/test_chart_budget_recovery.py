"""Budget recovery in a throw-away PostgreSQL. Never contact a provider."""
import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from app.datahub import backfill, service
from app.services import market_session, period_sources
from app.services.data_evidence import SH
from test_datahub import hub, postgres


def at(ymd, clock='17:00'):
    return datetime.fromisoformat(ymd+'T'+clock+':00').replace(tzinfo=SH)


def resource(day='2026-12-08', tm='09:35', code='601017', **extension):
    t=day.replace('-','')+tm.replace(':','')+'00'
    params=dict(full_code=code,interval='5',st=t,et=t,cq='n',lt=1)
    params.update(extension)
    return service.resource('kline_history',day,params)


async def seed(db, r, reason=backfill.BUDGET_REASON, *, seen=None, fill=True, api=None):
    async with db.begin() as c:
        await c.execute(text("""INSERT INTO data_gaps
           (dataset,key,reason,backfillable,last_try,next_retry)
           VALUES(:api,:key,:reason,:fill,:seen,NULL)"""),
           dict(api=api or r.name,key=r.key,reason=reason,fill=fill,seen=seen or at('2026-12-12')))


async def states(db):
    async with db.connect() as c:
        return (await c.execute(text("""SELECT dataset,key,reason,backfillable,last_try,next_retry
                                          FROM data_gaps ORDER BY dataset,key"""))).all()


@pytest.fixture
async def env(tmp_path,monkeypatch,hub):
    from app.chart_feed import local_daily
    async with hub.begin() as c:
        for d in ('2026-12-07','2026-12-08','2026-12-09','2026-12-10','2026-12-11'):
            await c.execute(text("""INSERT INTO wb_evidence(api,trade_date,payload,status)
                VALUES ('basic_stock_list',:date,'[{"dm":"601017.SH"},{"dm":"601059.SH"}]'::jsonb,'ready')"""),dict(date=d))
    def daily(code, cutoff):
        day=(datetime.fromisoformat(cutoff)-timedelta(days=1)).date().isoformat()
        return ([{'t':day,'sf':0,'v':100,'c':10}],None),{}
    monkeypatch.setattr(local_daily,'_unified',daily)
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    state=dict(now=at('2026-12-15'),tick=100.,remote=[],seen=[],present=set(),denied=None)
    monkeypatch.setattr(backfill,'_now',lambda:state['now'])
    monkeypatch.setattr(backfill,'_recover_after',0)
    monkeypatch.setattr(backfill,'monotonic',lambda:state['tick'])
    monkeypatch.setattr(backfill,'daily_history_active',lambda:False)

    async def calendar():
        return ['2026-12-07','2026-12-08','2026-12-09','2026-12-10','2026-12-11',
                '2026-12-15','2026-12-16','2026-12-17','2026-12-18']

    async def local(code,day,end,now,*,live):
        assert not live and end.hour==15
        state['seen'].append((code,day))
        grid=[day+' '+tm+':00' for tm in period_sources.hour_chart.FIVE]
        return dict(items=[dict(t=x) for x in grid if x in state['present']],
                    gaps=dict(missing_times=[x for x in grid if x not in state['present']]))

    async def wire(api,params,*,timeout,on_attempt):
        assert api=='kline_history'
        state['remote'].append(params['st'])
        if state['denied']:
            return dict(code=state['denied'],ok=False)
        t=datetime.strptime(params['st'],'%Y%m%d%H%M%S').isoformat(' ')
        return dict(ok=True,data=[dict(t=t,o=10,c=10,h=10,l=10,v=4,a=4000,pc=10)])

    monkeypatch.setattr(period_sources,'_five_day',local)
    monkeypatch.setattr(market_session,'stored_calendar',calendar)
    monkeypatch.setattr(backfill.liangmai,'chart_request',wire)
    return state


async def test_prior_day_local_recheck_and_nonbudget_rows_never_awaken(hub,env):
    await seed(hub,resource())
    env['present'].add('2026-12-08 09:35:00')
    for i,reason in enumerate(('上游读取失败：401','上游读取失败：403','权限不足','已正常终止','上游读取失败：429')):
        await seed(hub,resource(code=f'60120{i}'),reason)
    await seed(hub,resource(code='600198'),fill=False)
    await seed(hub,resource(code='600199'),api='kline_vip_history')
    await seed(hub,resource(code='600200',interval='1'))
    await seed(hub,resource(code='600201',tm='11:57'))
    await seed(hub,resource(code='600202'),seen=env['now'])
    before=await states(hub)
    await backfill.run_once()
    env['tick']+=100
    await backfill.run_once()
    assert await states(hub)==[r for r in before if r.key!=resource().key]
    assert env['remote']==[] and env['seen']==[('601017','2026-12-08')]


async def test_only_known_trade_evening_not_weekend_holiday_or_startup(hub,env,monkeypatch):
    await seed(hub,resource())
    before=await states(hub)
    for day,clock in [('2026-12-13','17:00'),('2026-12-14','17:00'), # Monday holiday in test calendar
                      ('2026-12-15','09:24'),('2026-12-15','13:45'),('2026-12-15','15:36'),
                      ('2026-12-15','23:50'),('2027-01-04','17:00')]:
        env['now']=at(day,clock)
        env['tick']+=100
        assert (await backfill.run_once())['status']=='idle'
    assert await states(hub)==before and not env['seen']
    env['now']=at('2026-12-15')
    monkeypatch.setattr(backfill,'_recover_after',env['tick']+60)
    assert (await backfill.run_once())['status']=='idle'
    assert (await states(hub))==before and env['remote']==[]
    env['tick']+=61
    assert (await backfill.run_once())['status']=='ready'
    assert env['remote']==['20261208093500']
    assert not await states(hub)
    assert period_sources.ParquetStore().read_frequency('601017','2026-12-08','5m')[0]['time']=='2026-12-08 09:35:00'


async def test_restart_and_multiple_anchors_share_daily_quota(hub,env,monkeypatch):
    for d in ['2026-12-07','2026-12-08','2026-12-09']:
        await seed(hub,resource(day=d))
    assert (await backfill.run_once())['status']=='ready'
    assert (await backfill.run_once())['status']=='idle'
    env['tick']+=61
    assert (await backfill.run_once())['status']=='ready'
    monkeypatch.setattr(backfill,'_recover_after',0)
    assert (await backfill.run_once())['status']=='gappy'
    assert len(env['remote'])==2 and len(await states(hub))==1
    env['tick']+=100
    assert (await backfill.run_once())['status']=='idle'
    env['tick']+=100
    env['now']+=timedelta(days=1)
    assert (await backfill.run_once())['status']=='ready'
    assert len(env['remote'])==3 and not await states(hub)


@pytest.mark.parametrize('code',[401,403,429,60036,'token_missing','permission_denied'])
async def test_permanent_error_does_not_become_budget_recovery(hub,env,code):
    await seed(hub,resource())
    env['denied']=code
    assert (await backfill.run_once())['status']=='gappy'
    initial=await states(hub)
    assert initial[0].reason.endswith(str(code)) and initial[0].next_retry is None
    env['now']+=timedelta(days=1)
    env['tick']+=61
    assert (await backfill.run_once())['status']=='idle'
    assert len(env['remote'])==1 and initial==await states(hub)


async def test_recheck_race_cannot_override_permission_decision(hub,env,monkeypatch):
    await seed(hub,resource())
    async def local(*args,**kwargs):
        async with hub.begin() as c:
            await c.execute(text("UPDATE data_gaps SET reason='403',backfillable=false"))
        return dict(items=[],gaps=dict(missing_times=['2026-12-08 09:35:00']))
    monkeypatch.setattr(period_sources,'_five_day',local)
    await backfill.run_once()
    assert env['remote']==[] and (await states(hub))[0].reason=='403'


async def test_file_quota_atomic_with_overlapping_requests(env):
    p=resource().params
    claims=await asyncio.gather(*(asyncio.to_thread(backfill._debit_exact,p,'2026-12-15')
                                  for _ in range(20)))
    assert sum(claims)==2



@pytest.mark.parametrize('mode',['missing_roster','unlisted','suspended','zero_volume','stale','unknown','no_bar'])
async def test_roster_and_positive_trading_evidence_both_required(hub,env,monkeypatch,mode):
    from app.chart_feed import local_daily
    if mode=='missing_roster':
        async with hub.begin() as c:
            await c.execute(text("DELETE FROM wb_evidence WHERE trade_date='2026-12-08'"))
    candle=dict(t='2026-12-07' if mode=='stale' else '2026-12-08',
                sf=None if mode=='unknown' else 0,v=0 if mode=='zero_volume' else 150,c=15.56)
    meta={'suspended':['2026-12-08']} if mode=='suspended' else {}
    revision=None if mode=='no_bar' else ([candle],None)
    monkeypatch.setattr(local_daily,'_unified',lambda *_:(revision,meta))
    await seed(hub,resource(code='601013' if mode=='unlisted' else '601059'))
    before=await states(hub)
    assert (await backfill.run_once())['status']=='idle'
    assert await states(hub)==before and env['remote']==[] and not env['seen']


async def test_unlisted_backlog_does_not_starve_valid_symbols(hub,env):
    for n in range(132):
        await seed(hub,resource(code=str(600100+n)))
    await seed(hub,resource())
    assert (await backfill.run_once())['status']=='ready'
    assert len(await states(hub))==132 and len(env['remote'])==1
