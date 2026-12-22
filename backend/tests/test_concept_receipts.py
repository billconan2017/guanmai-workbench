import json
from datetime import datetime
from pathlib import Path

from app.adapters import fuyao as f
from app.services import sector_evolution as se
from app.services import concept_receipts as cr
from test_sector_evolution import DAY, DAYS, pools, read, receipt

AT = DAY+'T16:00:00+08:00'


def save(directory, suffix, **data):
    p = directory / (DAY+'.'+suffix+'.json')
    p.write_text(json.dumps(dict(day=DAY, **data)))
    return p


def test_fuyao_mixed_symbols_and_types_excluded():
    t = datetime.fromisoformat(AT)
    ok = dict(thscode='885123.TI',name='概念甲',type='cn_concept')
    items = [dict(thscode='600001.SH',index_list=[
        ok, dict(ok,thscode='886200.TI'), dict(ok,thscode='881000.TI'),
        dict(ok,thscode='885222.TI',type='industry')])]
    stocks, missing = f.normalize_concepts(items,['600001','600002'],t)
    assert stocks['600001']['boards']=={'885123.TI':'概念甲','886200.TI':'概念甲'}
    assert missing=={'600002':'missing_symbol'}
    assert not f.normalize_concepts(items*2,['600001'],t)[0]


def test_no_leader_or_prior_in_dated_membership_and_no_lookahead(tmp_path):
    previous = DAYS[-2]+'T15:30:10+08:00'
    future = '2025-10-01T09:01:00+08:00'
    snap = read(tmp_path,pools(DAY)+[receipt(DAY, 'sector_of_stock:600001', [
        dict(name='概念甲',code='chgn_123')])])[DAY]
    day = lambda at: dict(at=at, boards={'885001.TI':'概念甲','chgn_1':'不能混入'})
    save(tmp_path,'pre.ths',source='ths',stocks={'600001':day(previous),'600002':day(AT),
                                                '000003':day(future),'600999':day(AT)})
    save(tmp_path,'local',hints={'000003':[dict(at=AT,source='youzi_sector_fund_concept',name='概念甲')]},
         prior={'000003':[dict(name='概念丙',key='chgn_5',source='lm_sector_member',at=previous),
                          dict(name='概念丁',key='chgn_1',source='lm_sector_member',at=future)]})
    assert list(se._frame(DAY,'concept',snap,tmp_path))==['chgn_123']
    assert list(se._frame(DAY,'concept_ths',snap,tmp_path))==['885001.TI']
    assert list(se._frame(DAY,'concept_prior',snap,tmp_path))==['prior:chgn_5']
    result=cr.explain(DAY,snap,tmp_path)
    assert result['counts']==dict(lm=1,ths=1,direct=2,hints=1,hint_only=1,prior=1,unknown=0)
    assert result['status']=='partial'
    assert result['items'][-1]['code']=='000003'


def test_close_snapshot_wins_only_for_verified_codes(tmp_path):
    session=read(tmp_path,pools(DAY))[DAY]
    def row(key, hour):
        return dict(at=DAY+f'T{hour}:50:00+08:00',boards={key:'甲'})
    save(tmp_path,'pre.lm',source='lm', stocks={'600001':row('chgn_101','08'),'600002':row('chgn_101','08')})
    path=save(tmp_path,'close.lm',source='lm',stocks={'600002':row('chgn_201','16')})
    frame=se._frame(DAY,'concept',session,tmp_path)
    assert frame['chgn_101']['count']==frame['chgn_201']['count']==1
    assert frame['chgn_101']['status']=='partial'
    path.write_text('unreadable')
    assert se._frame(DAY,'concept',session,tmp_path)['chgn_101']['count']==2
