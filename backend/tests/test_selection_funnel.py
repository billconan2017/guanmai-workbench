from app.services.selection_funnel import observation_pool
from app.services.recent_replay import choose_candidates


def rows(n=40):
    return [{'code':f'600{i:03}', 'name':f'股{i}', 'industry':f'行业{i//5}',
             'overlap':2, 'price':10, 'amount':2e8} for i in range(n)]


def test_observation_expands_without_filling_from_invalid_rows():
    source=rows()
    result=observation_pool(source)
    assert len(result['rows'])==30
    assert len(result['decisions'])==40
    assert result['rows']==source[:30]
    assert all(not r['selected'] for r in result['decisions'][30:])
    source[0]['amount']=None
    source[1]['price']=float('nan')
    source[2]['overlap']=1
    source[3]['name']='ST测试'
    result=observation_pool(source[:6]+[source[5]])
    assert [r['code'] for r in result['rows']]==['600004','600005']
    assert len(result['decisions'])==6


def test_observation_industry_capacity_and_auction_default_preserved():
    source=rows(12)
    for r in source:r['industry']='同一行业'
    assert len(observation_pool(source)['rows'])==5
    auction=[{'code':r['code'],'name':r['name'],'time':'2026-09-22',
              'qczf':3,'qccje':1e8,'qcwtje':1e8} for r in source]
    codes={r['code'] for r in source}
    assert len(choose_candidates(auction,'2026-09-22',codes))==3
    assert len(choose_candidates(auction,'2026-09-22',codes,limit=10))==10
    assert len(choose_candidates(auction,'2026-09-23',codes,limit=10))==0


def test_auction_missing_is_not_a_rule_rejection():
    from app.services.selection_funnel import auction_diagnostics
    observation=rows(5)
    auction=[{'code':'600001','time':'2026-09-22','qczf':9,'qccje':1e8,'qcwtje':1e8},
             {'code':'600002','time':'2026-09-21','qczf':3},
             {'code':'600003','time':'2026-09-22','qczf':3,'qccje':1e8,'qcwtje':1e8},
             {'code':'600004','time':'2026-09-22','qczf':3,'qccje':None}]
    result=auction_diagnostics(observation,auction,'2026-09-22',{'600003'},{'600003'})
    assert [r['status'] for r in result]==['missing','excluded','missing','selected','missing']
    assert [r['code'] for r in result if r['selected']]==['600003']
    assert '未覆盖' in result[0]['reason']
