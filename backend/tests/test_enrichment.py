from app.services.enrichment import membership, limit_evidence, daily_coverage

def e(data):return {'status':'ready','payload':data,'fetched_at':'2026-09-18T16:00:00+08:00'}

def test_membership_uses_industry_not_arbitrary_concept():
    ev={'sector_of_stock:300676':e([{'code':'chgn_1','name':'A股-热门概念-基因测序'},{'Code':'sw2_1','name':'A股-申万二级-医疗服务'}])}
    r=membership(ev,'300676')
    assert r['industry']=='医疗服务' and r['concepts']==['基因测序']
    assert membership({},'300676')['industry'] is None

def test_stale_limits_never_become_full_approval_from_pool():
    ev={'limit_prices:000993':e([{'t':'2026-09-14','h':20,'l':16}]),'stockpool_strong':e([{'dm':'000993','Ztp':21}])}
    r=limit_evidence(ev,'000993','2026-09-18')
    assert r['status']=='partial' and r['upper']==21 and r['lower'] is None
    assert r['latest_limit_date']=='2026-09-14'
    ev['stockpool_broken_board']=e([{'dm':'000993','ztp':22}])
    assert limit_evidence(ev,'000993','2026-09-18')['status']=='conflict'

def test_matching_limits_and_conflicting_same_day():
    ev={'limit_prices:000993':e([{'t':'2026-09-18','h':20,'l':16}])}
    assert limit_evidence(ev,'000993','2026-09-18')['status']=='ready'
    ev['paper_live_limits:000993']=e([{'t':'2026-09-18','h':21,'l':17}])
    assert limit_evidence(ev,'000993','2026-09-18')['status']=='conflict'

def test_coverage_excludes_target_and_reports_gaps_not_zero_bars():
    r=daily_coverage([{'t':'2026-09-16'}],['2026-09-16','2026-09-17','2026-09-18'],'2026-09-18')
    assert r['expected']==2 and r['present']==1 and r['missing']==['2026-09-17'] and r['status']=='partial'

def test_history_and_intraday_transient_failures_are_retryable():
    from app.services.autocollect import retry_needed
    assert retry_needed('history','done',[{'status':'error'}])
    assert retry_needed('intraday','done',[{'status':'local'}])
    assert not retry_needed('history','done',[{'status':'ready'}])
    assert not retry_needed('history','done',[{'status':'empty'}])
