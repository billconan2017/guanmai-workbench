from app.services.limit_calculation import reference_limits

def q(yc=17.97):return {'yc':yc,'t':'2026-09-18 15:00:00','p':19.6,'o':18.3,'h':19.77,'l':18.3}

def test_crosscheck_and_decimal_half_up():
 r=reference_limits('000993','闽东电力',q(),'2026-09-18',19.77)
 assert (r['upper'],r['lower'])==(19.77,16.17)
 assert r['status']=='calculated' and not r['execution_eligible']
 r=reference_limits('002453','华软科技',{'yc':4.85,'t':'2026-09-18'},'2026-09-18',5.34)
 assert (r['upper'],r['lower'])==(5.34,4.37)

def test_special_states_stale_quote_and_conflict():
 for name in ['ST测试','N测试','C测试','退市测试',None]:
  assert reference_limits('000993',name,q(),'2026-09-18')['status']=='unavailable'
 assert reference_limits('000993','测试',q(),'2026-09-21')['status']=='unavailable'
 assert reference_limits('000993','测试',q(),'2026-09-18',20)['status']=='conflict'
 assert reference_limits('000993','测试',{**q(),'h':25},'2026-09-18')['status']=='conflict'

def test_board_rates_and_unsupported_instruments():
 quote={'yc':10,'t':'2026-09-18'}
 for code in ['300676','301001','688758']:
  r=reference_limits(code,'测试',quote,'2026-09-18')
  assert (r['upper'],r['lower'])==(12,8)
 assert reference_limits('510300','基金',quote,'2026-09-18')['status']=='unavailable'
 assert reference_limits('000993','测试',{**quote,'yc':0.1},'2026-09-18')['status']=='unavailable'
