from app.services.auction_evidence import merge_rankings, RANKINGS

DAY='2026-11-16'
def row(code,**kw):return dict(code=code,time=DAY,period=0,qczf=3,qccje=20000000,qcwtje=80000000,**kw)
def result(rows):return dict(ok=True,data=rows)

def test_union_deduplicates_and_records_sources():
    out=merge_rankings({RANKINGS[0]:result([row('600001')]),RANKINGS[1]:result([row('600001'),row('600002')])},DAY)
    assert [r['code'] for r in out['data']]==['600001','600002']
    assert out['data'][0]['_auction_sources']==list(RANKINGS[:2])
    assert out['_meta']['partial']

def test_conflicting_rankings_do_not_create_an_eligible_candidate():
    r=row('600001');r['qczf']=5
    out=merge_rankings({RANKINGS[0]:result([row('600001')]),RANKINGS[1]:result([r])},DAY)
    assert out['data']==[] and not out['ok']
    assert out['_meta']['conflictCodes']==['600001']

def test_wrong_date_tail_session_and_failed_payload_are_not_admitted():
    wrong=row('600001');wrong['time']='2026-11-13'
    tail=row('600002');tail['period']=1
    out=merge_rankings({RANKINGS[0]:result([wrong,tail]),RANKINGS[1]:dict(ok=False,data=[row('600003')])},DAY)
    assert not out['ok'] and not out['data']

def test_missing_field_can_be_completed_without_overwriting_valid_price():
    r=row('600001');r['qcwtje']=None
    out=merge_rankings({RANKINGS[0]:result([r]),RANKINGS[1]:result([row('600001')])},DAY)
    assert out['data'][0]['qcwtje']==80000000 and out['data'][0]['qczf']==3
