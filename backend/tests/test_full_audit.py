"""Official examples can be stale/invalid; do not confuse those with provider outages."""
import importlib.util
from pathlib import Path
spec=importlib.util.spec_from_file_location('audit_all',Path(__file__).resolve().parents[2]/'scripts/audit_all_endpoints.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def test_disclosed_quarter_and_fund_enum():
 op={'operationId':'rank_profit_ability','parameters':[{'name':'year','required':True,'example':'2023'},{'name':'quarter','required':True,'example':''}]}
 assert m.sample_params(op,'2026-09-18')=={'year':'2025','quarter':'4'}
 op={'operationId':'fund_kline_history','parameters':[{'name':'interval','example':'d'}]}
 assert m.sample_params(op,'2026-09-18')['interval']=='Day'

def test_tail_auction_semantics_and_compact_tick_dates():
 op={'operationId':'auction_tail_grab_change','parameters':[{'name':'tradeDate','required':True,'example':'2025-03-04'}]}
 assert m.sample_params(op,'2026-09-18')=={'tradeDate':'2026-09-18','period':'1','type':'4'}
 op={'operationId':'market_tick_history','parameters':[{'name':'trade_date','required':True,'example':'20260813','x-format':'YYYYMMDD'}]}
 assert m.sample_params(op,'2026-09-18')['trade_date']=='20260918'

async def test_full_audit_uses_metered_gateway_and_reuses_identical_samples(tmp_path,monkeypatch):
 import json
 from argparse import Namespace
 import httpx
 from app.config import Settings
 from app.liangmai import client
 from app.liangmai.attempt_budget import AttemptBudget
 from app.services.data_evidence import SH
 from datetime import datetime
 monkeypatch.setenv('GUANMAI_STATE',str(tmp_path))
 monkeypatch.setenv('GUANMAI_AUDIT_SAMPLE_ROOT',str(tmp_path/'samples'))
 monkeypatch.setenv('LIANGMAI_TOKEN','test-only')
 monkeypatch.setattr(m,'dotenv_values',lambda path:{})
 config=Settings(_env_file=None,liangmai_token='test-only')
 monkeypatch.setattr(client,'get_settings',lambda:config)
 hits=[]
 async def mock_connect(self):
  def reply(req):
   name=req.url.path.split('/')[-1];hits.append(name)
   if name=='basic_bj_stock_list':return httpx.Response(500)
   return httpx.Response(200,json={'code':0,'data':[{'code':'600198','name':'sample'}]})
  self._http=httpx.AsyncClient(transport=httpx.MockTransport(reply))
  self._attempt_budget=AttemptBudget(tmp_path/'mock-meter.db',lambda:datetime(2026,12,12,16,10,tzinfo=SH))
 monkeypatch.setattr(client.LiangmaiClient,'connect',mock_connect)
 names=['basic_stock_list','basic_bj_stock_list']
 spec=tmp_path/'api.json';out=tmp_path/'out.json'
 spec.write_text(json.dumps({'paths':{n:{'post':{'operationId':n,'parameters':[]}} for n in names}}))
 args=Namespace(spec=spec,output=out,day='2026-12-11',previous_day='2026-12-10',timeout=1,spacing=0,
                quarter=None,resume=False,retest=False,recheck=[],history_report=None)
 await m.run(args)
 result=json.loads(out.read_text())
 assert sorted(hits)==sorted(names)
 assert result['completed']==result['total']==2
 assert next(r for r in result['items'] if r['api']=='basic_bj_stock_list')['http_status']==500
 assert (tmp_path/'gateway_budget.sqlite3').exists()
 assert 'test-only' not in out.read_text()
 from app.services.audit_samples import read
 assert read('basic_stock_list')['rows'][0]['code']=='600198'

def test_live_progress_uses_held_run_not_an_old_checkpoint(tmp_path):
 import fcntl,json
 from app.services.research import audit_progress
 path=tmp_path/'interface_audit_today.audit.lock'
 cp=tmp_path/'.interface_audit_today.json.checkpoint'
 with path.open('a') as writer:
  fcntl.flock(writer,fcntl.LOCK_EX)
  assert audit_progress(tmp_path,255)['completed']==0
  cp.write_text(json.dumps({'completed':1,'total':255,'items':[{'api':'market_quote','status':'error','http_status':403}]}))
  info=audit_progress(tmp_path,255)
  assert info['affected'][0]['http_status']==403 and info['completed']==1
 assert audit_progress(tmp_path,255) is None

def test_audit_samples_are_bounded_private_and_never_used_for_a_different_request(tmp_path,monkeypatch):
 from app.services import audit_samples as samples
 import json
 monkeypatch.setenv('GUANMAI_AUDIT_SAMPLE_ROOT',str(tmp_path))
 api='market_quote';params={'ts_code':'600198'};token='canary-unpublished'
 rows=[{'code':'600198','t':'2026-12-11 09:45:00','p':10,'authorization':'bad',
        'nested':{'accessToken':token,'v':token,'url':'https://example.invalid/?token=abc'}} for _ in range(180)]
 meta=dict(status='ready',first_date='2026-12-11',last_date='2026-12-11')
 for day in (7,8,9,10,11):
  samples.save(api,params,rows,meta,'2026-12-11',f'2026-12-{day:02}T10:00:00+08:00',token)
 r=samples.read(api)
 assert len(list((tmp_path/api).glob('*.json')))==samples.KEEP_PER_API
 assert len(r['rows'])<=samples.MAX_ROWS and r['total_rows']==180 and r['truncated']
 serialized=json.dumps(r)
 assert token not in serialized and 'accessToken' not in serialized and 'authorization' not in serialized and 'token=abc' not in serialized
 assert samples.read(api,params,'2026-12-11')
 assert not samples.read(api,{'ts_code':'000555'},'2026-12-11')
 assert not samples.read(api,params,'2026-12-09')
 rows[0]['code']='000555'
 samples.save(api,params,rows,meta,'2026-12-11','2026-12-11T10:01:00+08:00',token)
 assert not samples.read(api,params,'2026-12-11') or samples.read(api,params,'2026-12-11')['rows'][0]['code']=='600198'
