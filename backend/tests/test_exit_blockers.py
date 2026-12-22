from datetime import datetime
import pytest
from app.services import paper_account as account
from app.services.data_evidence import SH

NOW = datetime(2026, 12, 8, 9, 31, 27, tzinfo=SH)
DAY = '2026-12-08'
CODE = '600198'
QUOTE = dict(t='2026-12-08 09:30:52',p=7.51,h=7.83,l=7.51,v=100,yc=8.34)
LIMITS = dict(t=DAY,h=9.17,l=7.51,source='rule_crosschecked_pool')


@pytest.mark.parametrize('quote,limits,category',[
    ({}, LIMITS, 'quote_unavailable'),
    (dict(QUOTE,t='2026-12-08 09:26:00'), LIMITS, 'quote_unavailable'),
    (QUOTE, dict(LIMITS,t='2026-12-07'), 'limits_unavailable'),
    (QUOTE, {}, 'limits_unavailable'),
    (QUOTE, LIMITS, 'at_lower_limit'),
    (dict(QUOTE,p=7.50), LIMITS, 'price_conflict'),
    (dict(QUOTE,p=7.60,h=7.60,l=7.60), LIMITS, 'single_price'),
    (dict(QUOTE,p=7.60,h=None,l=None), LIMITS, 'range_unavailable'),
    (dict(QUOTE,p=7.60,h=None), LIMITS, 'range_unavailable'),
    (dict(QUOTE,p=7.60,l=None), LIMITS, 'range_unavailable'),
    (dict(QUOTE,p=7.60,h=7.2), LIMITS, 'range_unavailable'),
    (dict(QUOTE,p=7.60,h=7.59), LIMITS, 'quote_range_conflict'),
    (dict(QUOTE,p=7.60,l=7.61), LIMITS, 'quote_range_conflict'),
    (dict(QUOTE,p=7.60,h=7.60), LIMITS, None),
    (dict(QUOTE,p=7.60,l=7.60), LIMITS, None),
    (dict(QUOTE,p=7.60), LIMITS, None),
])
def test_exit_check_records_inputs_and_keeps_fill_conditions(quote, limits, category):
    state=account.initial(datetime(2026,12,7,9,0,tzinfo=SH))
    state['positions']=[dict(id='test',signal_id=1,code=CODE,name='大唐电信',shares=100,
        cost=830,price=8.26,mark=7.51,mark_at='2026-12-08 09:30:01',buy_day='2026-12-07',high_water=8.34)]
    state,day=account.advance(state,NOW,['2026-12-07',DAY],[],
                              {CODE:dict(quote=quote,limits=[limits])},{})
    if category is None:
        assert day['sells']==1 and state['orders'][0]['reason']=='止损4%'
        return
    assert day['sells']==0
    blocked=day['decisions'][0]
    assert blocked['exit_blocker']==category and blocked['exit_trigger']=='止损4%'
    evidence=blocked['exit_evidence']
    assert evidence['quote_at']==quote.get('t') and evidence['price']==quote.get('p')
    assert evidence['lower']==(limits.get('l') if limits.get('t')==DAY else None)
    assert evidence['checked_at']==NOW.isoformat() and evidence['shares']==100


def test_conflicting_quote_preserves_mark_and_independent_valid_exit():
    state=account.initial(datetime(2026,12,7,9,0,tzinfo=SH))
    baseline=dict(shares=100,cost=830,price=8.26,mark=8.26,
                  mark_at='2026-12-08 09:30:01',buy_day='2026-12-07',high_water=8.34)
    valid_code='600814'
    state['positions']=[dict(baseline,id=str(i),signal_id=i,code=code,name=code)
                        for i,code in enumerate([CODE,valid_code])]
    packets={CODE:dict(quote=dict(QUOTE,p=9.07),limits=[LIMITS]),
             valid_code:dict(quote=dict(QUOTE,p=7.60),limits=[LIMITS])}
    state,daily=account.advance(state,NOW,['2026-12-07',DAY],[],packets,{})
    assert [(o['code'],o['reason']) for o in state['orders']]==[(valid_code,'止损4%')]
    blocked=daily['decisions'][0]
    assert blocked['exit_trigger']=='止盈8%' and blocked['exit_blocker']=='quote_range_conflict'
    assert blocked['exit_evidence']['price']==9.07
    first=state['positions'][0]
    assert first['mark']==8.26 and first['high_water']==8.34 and first['mark_at']==baseline['mark_at']
    assert daily['stale_codes']==[CODE]
    packets[CODE]['quote'].update(p=8.26,h=8.30)
    state,daily=account.advance(state,NOW,['2026-12-07',DAY],[],packets,{})
    assert len(state['orders'])==1 and daily['stale_codes']==[]
    packets[CODE]['quote'].update(p=7.60,h=7.83)
    state,_=account.advance(state,NOW,['2026-12-07',DAY],[],packets,{})
    assert [o['code'] for o in state['orders']]==[valid_code,CODE]
