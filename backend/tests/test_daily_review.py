from datetime import datetime
import json
import pytest
from app.services import daily_review as review

DAY='2026-12-11'
STAMP=DAY+'T09:36:07+08:00'


def scenario():
    signal={'id': 7, 'code':'600198', 'name':'大唐电信', 'created_at':STAMP,
            'evidence':{'row':{'code':'600198','reasons':['强势池']},'previous_date':'2026-12-10'}}
    d={'code':signal['code'], 'signal_id':7, 'state':'waiting',
       'decision_outcome':{'closed':True,'kind':'data_gap','reason':'缺分钟','as_of':STAMP}}
    return [signal],{'days':[{'day':DAY,'decisions':[d]}], 'orders':[]}


def test_historical_waiting_is_a_projection_only():
    signals,acct=scenario()
    frozen=json.dumps(acct)
    d=review._summarize(DAY,signals,acct)
    assert d['closed']==d['raw_waiting']==1 and d['breakdown']=={'data_gap':1}
    assert d['items'][0]['reason']=='缺分钟' and json.dumps(acct)==frozen


def test_signal_tag_cannot_claim_other_symbol_or_day():
    signals,acct=scenario()
    acct['days'][0]['decisions'][0]['decision_outcome']['kind']='bought'
    acct['orders']=[dict(at=STAMP,signal_id=7,code='600519',side='buy'),
                    dict(at=STAMP.replace(DAY,'2026-12-10'),signal_id=7,code='600198',side='buy')]
    assert review._summarize(DAY,signals,acct)['breakdown']=={'unknown':1}
    acct['orders'].append(dict(at=STAMP,signal_id=7,code='600198',side='buy',price=4.5,shares=300,reason='确认'))
    result=review._summarize(DAY,signals,acct)
    assert result['breakdown']=={'bought':1}
    assert result['items'][0]['events'][-1]['kind']=='fill'


def test_follow_through_separates_missing_from_unbought(monkeypatch):
    rows=[dict(code=str(i),signal_id=i,kind=k,name='n',reason='r',industry=None,closed=True)
          for i,k in enumerate(('data_gap','unknown','setup','blocked','bought','setup'))]
    monkeypatch.setattr(review,'_next_close',lambda code,*a: None if code=='5' else {'pct':-1 if code=='3' else 1})
    report=review.follow_through('2026-12-10',DAY,rows)
    assert report['post_hoc'] and report['counts']==dict(rose=1,fell=1,held=1,unverified=2,missing=1)


async def test_close_archive_trading_days_only(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_REVIEW_ROOT',str(tmp_path))
    async def fake(day):
        return dict(day=day,is_closed=True)
    monkeypatch.setattr(review,'report',fake)
    monkeypatch.setattr(review,'close_research',fake)
    for dt in ('2026-12-13 17:50','2026-12-11 14:50','2026-12-10 17:50'):
        await review.archive(datetime.fromisoformat(dt).replace(tzinfo=review.SH),[DAY])
    assert not list(tmp_path.rglob('*.json'))
    for hm in ('17:50','17:50','23:55'):
        await review.archive(datetime.fromisoformat(DAY+' '+hm).replace(tzinfo=review.SH),[DAY])
    assert sorted(p.name for p in tmp_path.rglob('*.json'))==['close-1750.json','close-2355.json']
    assert json.loads((tmp_path/DAY/'close-2355.json').read_text())['research']['day']==DAY


async def test_archive_view_failure_does_not_relabel_or_drop_other_evidence(monkeypatch):
    from app.services import sector_evolution, trade_attribution, experiment_lab, limit_diary

    async def sector(day,window,kind):
        assert window==20
        if kind=='industry':
            raise TimeoutError()
        if kind=='concept':
            return {'day':'2026-12-10','status':'ready'}
        return dict(day=day,status='partial',sample_days=4)

    async def ledger(day):
        return dict(day=day,total=float('nan'),status='ready')

    async def lab(day):
        return dict(day=day,status='frozen',automatic_activation=False)

    async def diary(day,window):
        return dict(day=day,status='ready',window=window,execution_eligible=False)

    monkeypatch.setattr(limit_diary,'workbench_report',diary)
    monkeypatch.setattr(sector_evolution,'report',sector)
    monkeypatch.setattr(trade_attribution,'report',ledger)
    monkeypatch.setattr(experiment_lab,'report',lab)
    data=await review.close_research(DAY)
    assert data['views']['lab']==await lab(DAY)
    assert data['views']['diary']==await diary(DAY,20)
    assert data['views']['auction']['sample_days']==4
    for key in ('industry','concept','attribution'):
        assert data['views'][key]['status']=='missing'
    assert set(data['incomplete'])=={'industry','concept','auction','attribution'}
    json.dumps(data,allow_nan=False)


async def test_future_day_rejected():
    from app.routers.workbench import daily_review
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await daily_review(datetime.max.date())
    assert exc.value.status_code==422
