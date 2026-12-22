from datetime import datetime, date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services import limit_diary as ld

# Weekdays with a synthetic closure and no current stock master or network.
DAYS = [(date(2025,6,1)+timedelta(days=n)).isoformat() for n in range(62)
        if (date(2025,6,1)+timedelta(days=n)).weekday()<5][-40:]
DAY = DAYS[-1]
YDAY = DAYS[-2]
NOW = datetime.fromisoformat(DAY+'T17:30:00+08:00')
UP, BROKEN = ld.se.LIMIT, ld.se.BROKEN


def row(code, n=1, group='软件', **more):
    return {'dm':code,'mc':'样本'+code,'lbc':n,'hy':group,'zf':10,'fbt':'092500',
            'lbt':'105511','zbc':2,'cje':13200,**more}


def receipt(day, up=None, broken=None, at='15:40:00'):
    src={UP:up if up is not None else [row('600001'),row('600002')],
         BROKEN:broken if broken is not None else [row('600099',zdf=-1.5)]}
    return src,{k:day+'T'+at+'+08:00' for k in src}


def result(sessions,window=10):
    return ld._result(DAY,window,DAYS,sessions,NOW)


@pytest.fixture
def sessions():
    return {d:receipt(d,[row(f'60{i:04}'),row(f'30{i:04}')]) for i,d in enumerate(DAYS)}


def test_real_code_cohort_not_ratio_of_daily_counts(sessions):
    base=[row('000001'),row('000002'),row('600003',2),
          row('600004',3),row('600005',6),row('600006',7),row('600007',9)]
    for i in range(9):
        d=DAYS[-2-i]
        sessions[d]=receipt(d,[row(r['dm'],r['lbc']-i) for r in base if r['lbc']>i])
    sessions[DAY]=receipt(DAY,[row('000001',2),row('000001',2),row('600003',3),
        row('600005',7),row('600006',8),row('600007',10),row('600008')])
    r=result(sessions)
    assert r['status']=='ready' and not r['execution_eligible']
    assert r['today']['previous_day']==YDAY and r['today']['eligible']==7
    assert r['today']['advanced']==5 and r['today']['promotion_rate']==71.43
    assert [p['height'] for p in r['ladder']]==[10,8,7,3,2,1]
    assert r['today']['first']==1 and r['today']['consecutive']==5
    assert r['leaders'][0]['code']=='600007' and r['leaders'][0]['previous_height']==9
    assert len(r['leader_history'])==10
    assert r['leader_history'][-1]['leaders']==r['leaders']
    assert r['leader_history'][-2]['height']==9
    assert r['leader_history'][-2]['leaders'][0]['day']==YDAY
    assert r['leaders'][0]['last_at']=='10:55:11' and r['leaders'][0]['open_count']==2
    p=r['promotions']
    assert [v['rate'] for v in p]==[50,100,0,None,None,100,100]
    assert [v['code'] for v in p[-1]['stocks']]==['600007','600006']
    assert p[0]['missed'][0]['day']==YDAY
    assert p[0]['missed'][0]['code']=='000002'
    assert p[0]['stocks'][0]['day']==DAY
    assert r['broken_stocks'][0]['change_pct']==-1.5
    assert r['today']['seal_rate']==85.71


def test_industry_diff_and_streak_follow_dated_names(sessions):
    sessions[DAYS[-3]]=receipt(DAYS[-3],[row('000001',group='汽车')])
    sessions[YDAY]=receipt(YDAY,[row('000001',2,'汽车'),row('000002',1,'光伏')])
    sessions[DAY]=receipt(DAY,[row('000001',3,'电力'),row('000002',2,'光伏'),row('000003',1,'光伏')])
    sectors={s['name']:s for s in result(sessions)['sectors']}
    new=sectors['电力']
    assert new['trend']=='新起' and new['previous']==0 and new['new_count']==0
    assert sectors['汽车']['trend']=='退潮' and sectors['汽车']['count']==0
    s=sectors['光伏']
    assert s['trend']=='扩散' and s['streak']==2 and s['new_count']==s['retained']==1
    assert s['history'][-3:]==[0,1,2]
    assert [p['code'] for p in s['stocks']]==['000002','000003']


def test_tied_highest_all_listed_and_zero_eligible_not_zero_percent(sessions):
    leaders=result(sessions)['leaders']
    assert len(leaders)==2 and all(r['height']==1 for r in leaders)
    assert result(sessions)['promotions'][1]['rate'] is None
    assert result(sessions)['today']['phase']=='持平'
    assert result(sessions)['today']['percentile']==50


def test_no_false_promotions_or_first_board_when_height_missing(sessions):
    sessions[DAY]=receipt(DAY,[row('600001',None),row('000002',1)])
    r=result(sessions)
    assert r['status']=='partial' and r['gaps']
    assert r['today']['limit_up']==2 and r['today']['first'] is None
    assert r['today']['height'] is r['today']['advanced'] is r['today']['promotion_rate'] is None
    assert not r['leaders'] and r['promotions'][0]['rate'] is None
    assert r['ladder'][-1]['label']=='高度未核'


def test_disputed_height_is_unverified_not_an_elimination(sessions):
    sessions[YDAY]=receipt(YDAY,[row('600001',1)])
    sessions[DAY]=receipt(DAY,[row('600001',3)])
    r=result(sessions)
    assert r['today']['promotion_rate'] is None
    p=r['promotions'][0]
    assert not p['missed'] and p['rate'] is None
    assert p['unverified'][0]['code']=='600001'


def test_missing_previous_not_replaced_and_missing_anchor_not_rolled_back(sessions):
    del sessions[YDAY]
    r=result(sessions)
    assert r['today']['phase']=='待核' and r['history'][-2]['status']=='missing'
    assert r['today']['eligible'] is r['today']['advanced'] is None
    s=r['sectors'][0]
    assert s['history'][-2] is s['new_count'] is s['previous'] is None
    assert s['streak']==1 and s['trend']=='待核'
    del sessions[DAY]
    r=result(sessions)
    assert r['status']=='missing' and r['reason'] and r['gaps']
    assert not r['ladder'] and not r['sectors'] and r['today']['limit_up'] is None


def test_pool_without_broken_receipt_is_not_a_perfect_seal(sessions):
    sessions[DAY]=receipt(DAY,broken=[])
    r=result(sessions)
    assert r['status']=='partial' and r['today']['limit_up']==2
    assert r['today']['seal_rate'] is r['today']['broken'] is None
    assert r['today']['phase']=='待核' and r['sectors'][0]['broken'] is None


def test_conflicts_dates_and_intraday_stamps_are_explicit(sessions):
    sessions[DAY]=receipt(DAY,[row('000001')],[row('000001')])
    assert result(sessions)['today']['seal_rate'] is None
    sessions[DAY]=receipt(DAY,[row('000001'),row('000001',2)])
    assert result(sessions)['today']['limit_up'] is None
    sessions[DAY]=receipt(DAY,[row('000001',trade_date=YDAY)])
    assert result(sessions)['today']['limit_up'] is None
    sessions[DAY]=receipt(DAY,at='17:31:00')
    assert result(sessions)['status']=='missing'
    sessions[DAY]=receipt(DAY,at='10:00:00')
    r=result(sessions)
    assert r['today']['phase']=='待核' and r['status']=='partial' and r['gaps']
    assert not r['today']['final'] and r['leaders'][0]['last_at'] is None


@pytest.mark.parametrize('count,broken,expected',[
    (4,1,'高潮'), (1,4,'冰点'), (2,2,'退潮'), (3,2,'分歧'), (2,1,'持平'),
])
def test_phase_uses_strictly_prior_complete_sessions(sessions,count,broken,expected):
    sessions[DAY]=receipt(DAY,[row(f'6000{i:02}') for i in range(count)],
                          [row(f'3000{i:02}') for i in range(broken)])
    r=result(sessions)
    assert r['today']['phase']==expected and r['today']['sample_days']==20
    assert r['history'][-2]['percentile']==50
    for d in DAYS[-21:-10]:
        del sessions[d]
    latest=result(sessions)['today']
    assert latest['sample_days']==9 and latest['phase']=='待核' and latest['percentile'] is None


def test_local_parquet_can_refresh_without_contaminating_shared_evidence(sessions):
    sessions[DAY]=receipt(DAY,at='09:30:00')
    src,stamps=sessions[DAY]
    late=DAY+'T14:58:00+08:00'
    snapshot=SimpleNamespace(body={'day':DAY},sources={
        UP:([row('600001')],late), BROKEN:([row('300002')],YDAY+'T15:55:00+08:00')})
    store=SimpleNamespace(read=lambda *_:snapshot)
    merged=ld._with_archives(DAYS,sessions,NOW,store)
    assert len(src[UP])==2 and len(merged[DAY][0][UP])==1
    assert merged[DAY][2][UP]=='mood-snapshot' and merged[DAY][1][BROKEN].hour==9
    assert merged[DAY][0][BROKEN]==src[BROKEN]
    assert stamps[UP].endswith('09:30:00+08:00')
    snapshot.sources[UP]=([row('000001')],DAY+'T19:30:00+08:00')
    assert len(ld._with_archives(DAYS,sessions,NOW,store)[DAY][0][UP])==2


async def test_exchange_sessions_only_no_extra_dates(monkeypatch,sessions,tmp_path):
    monkeypatch.setattr(ld,'stored_calendar',AsyncMock(return_value=DAYS+['2025-08-04']))
    store=ld.SnapshotStore(tmp_path)
    monkeypatch.setattr(ld,'SnapshotStore',lambda:store)
    load=AsyncMock(return_value=sessions)
    monkeypatch.setattr(ld.se,'_sessions',load)
    for w in (5,10,20):
        r=await ld.report(DAY,w)
        assert [d['day'] for d in r['history']]==DAYS[-w:]
        assert r['today']['sample_days']==20
    assert all(call.args==(tuple(DAYS),) for call in load.await_args_list)
    for closed in ('2025-08-02','2025-08-05','2999-01-01'):
        r=await ld.report(closed)
        assert r['status']=='missing' and r['reason'] and r['history']==[]
    assert load.await_count==3
    with pytest.raises(ValueError):
        await ld.report(DAY,7)
