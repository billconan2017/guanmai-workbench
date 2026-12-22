from datetime import datetime, timedelta

from app.services import paper_account as account
from app.services.data_evidence import SH


def test_hold_notes_aggregate_without_orders_and_expire_on_the_next_day():
    now = datetime(2026,12,8,10,tzinfo=SH)
    day = now.date().isoformat()
    cal = [day,'2026-12-09']
    state = account.initial(now)
    position = dict(code='000555',name='测试',id='1',signal_id=1,buy_day=day,
                    shares=100,mark=13,price=13,cost=1300,high_water=13)
    state['positions'] = [position]
    for minutes in [0,1,1]:
        state,daily = account.advance(state,now+timedelta(minutes=minutes),cal,[],{}, {})
    assert daily['hold_notes']==[dict(code='000555',day=day,first_at=now.isoformat(),
        last_at=(now+timedelta(minutes=1)).isoformat(), ticks=2,reason='T+1 锁定')]
    assert list(state['hold_flags'])==['000555:'+day]
    assert daily['decisions']==[] and state['orders']==[]
    state,daily=account.advance(state,now.replace(hour=12),cal,[],{}, {})
    assert daily['hold_notes'][0]['ticks']==2
    state,daily=account.advance(state,now+timedelta(days=1),cal,[],{}, {})
    assert daily['hold_notes']==[] and state['hold_flags']=={} and state['orders']==[]


def test_prior_position_with_no_available_shares_is_distinguished():
    now = datetime(2026,12,8,10,tzinfo=SH)
    state = account.initial(now)
    state['positions'] = [dict(code='000555',name='测试',id='1',buy_day='2026-12-07',
        shares=100,last_buy_day='2026-12-08',last_buy_shares=100,price=13,mark=13,cost=1300,high_water=13)]
    state,daily=account.advance(state,now,['2026-12-08'],[],{}, {})
    assert daily['hold_notes'][0]['reason']=='无可卖股份'
    assert not daily['decisions'] and not state['orders']
