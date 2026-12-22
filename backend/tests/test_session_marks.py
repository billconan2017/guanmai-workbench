from copy import deepcopy
from datetime import datetime
import pytest
from app.services.data_evidence import SH
from app.services.session_marks import apply_marks,session_end,verify


@pytest.mark.parametrize('slot',['11:30','15:00'])
def test_session_close_marks_keep_cash_orders_and_trailing_state(slot):
    day='2026-11-27'
    target=f'{day} {slot}:00'
    now=datetime.fromisoformat(target).replace(tzinfo=SH,minute=int(slot[-2:])+5)
    assert session_end(now)==slot
    state=dict(cash=61345.43,orders=[{'side':'buy'}]*2,open_day=day,opening_equity=100000,
               rules={'initial_cash':100000},positions=[])
    results={}
    for code,price,shares in [('000530',15.92,1200),('600814',9.47,2000)]:
        state['positions'].append(dict(id=code,code=code,shares=shares,high_water=20,mark=20,mark_at=f'{day} 11:21:00'))
        bar=dict(t=target,o=price,h=price,l=price,c=price,v=100)
        quote=dict(p=price,t=target,v=500)
        assert 'price' not in verify(target,now,{**quote,'t':f'{day} 11:21:00'},[bar])
        assert 'price' not in verify(target,now,{**quote,'p':price+.01},[bar])
        assert 'price' not in verify(target,now,quote,[{**bar,'t':f'{day} 11:25:00'}])
        results[code]=verify(target,now,quote,[bar])
    daily={'buys':2}
    assert apply_marks(state,daily,results,now,slot)
    assert daily['equity']==99389.43 and daily['daily_pnl']==-610.57
    assert state['cash']==61345.43 and len(state['orders'])==2
    assert all(p['high_water']==20 for p in state['positions'])
    before=deepcopy(state)
    assert apply_marks(state,daily,results,now,slot) and state==before
    assert not apply_marks(state,daily,{**results,'000530':{'reason':'冲突'}},now,slot)
    assert state['positions'][0]['mark_at']==before['positions'][0]['mark_at']
    assert daily['stale_codes']==['000530']
