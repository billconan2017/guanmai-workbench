"""Resume every stock in the current A-share directory via the shared web collector."""
import argparse,json,time,urllib.request,urllib.error,fcntl,sys
from pathlib import Path
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1]
BASE='http://127.0.0.1:8899/api/workbench/daily-backfill'
def priority_key(code):
 return (0 if code.startswith(('300','301')) else 1 if code.startswith(('002','003')) else 2,code)
def request(url,data=None):
 req=urllib.request.Request(url,data=json.dumps(data).encode() if data is not None else None,headers={'Content-Type':'application/json'})
 with urllib.request.urlopen(req,timeout=180) as r:return json.load(r)
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--start',required=True);ap.add_argument('--end',required=True);ap.add_argument('--retry-incomplete',action='store_true');ap.add_argument('--limit',type=int,default=0);ap.add_argument('--reuse-local',action='store_true');ap.add_argument('--priority-growth-sme',action='store_true');a=ap.parse_args()
 out=ROOT/'data/research'/f'market_daily_{a.start}_{a.end}.json';out.parent.mkdir(parents=True,exist_ok=True)
 with (out.parent/'market_daily_backfill.lock').open('w') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  def save(report):
   tmp=out.with_suffix('.tmp');tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2));tmp.replace(out)
  url=BASE+'?start='+a.start+'&end='+a.end
  for attempt in range(10):
   try:initial=request(url);break
   except (urllib.error.URLError,TimeoutError):
    if attempt==9:raise
    time.sleep(2)
  if a.priority_growth_sme:initial['stocks'].sort(key=lambda r:priority_key(r['code']))
  reused=0
  if a.reuse_local:
   sys.path.insert(0,str(ROOT/'backend'))
   from app.services.daily_warehouse import reuse_cached
   ipo=request(BASE.rsplit('/',1)[0]+'/data-query',{'api':'basic_ipo_calendar','params':{}})
   offerings={str(r.get('zqdm')):r for r in ipo.get('rows',[])} if ipo.get('status')=='ready' else {}
   done={r['code'] for r in initial['items'] if r['status'] in ('complete','not_applicable')}
   for i,r in enumerate(initial['stocks']):
    if r['code'] not in done:reused+=reuse_cached(r['code'],a.start,a.end,initial['sessions'],offerings.get(r['code']))
    if i%200==0:print(json.dumps({'audit_checked':i+1,'reused':reused}),flush=True)
   refreshed=request(url);initial.update(items=refreshed['items'],counts=refreshed['counts'])
  checked={r['code']:r for r in initial['items']}
  # Default resume avoids repeating completed attempts; explicit retry examines unresolved symbols.
  todo=[r['code'] for r in initial['stocks'] if r['code'] not in checked or a.retry_incomplete and checked[r['code']]['status'] not in ('complete','not_applicable')]
  if a.limit:todo=todo[:a.limit]
  report={'start':a.start,'end':a.end,'state':'running','universe':len(initial['stocks']),'sessions':initial['sessions'],'scope':initial['scope'],'priority':'创业板 → 原中小板（002/003）→ 其余股票' if a.priority_growth_sme else '股票目录顺序','reused_local':reused,'pending':len(todo),'processed_this_run':0,'started_at':datetime.now().astimezone().isoformat(),'counts':initial['counts']};save(report)
  print(json.dumps(report,ensure_ascii=False),flush=True)
  for i in range(0,len(todo),20):
   batch=todo[i:i+20]
   for attempt in range(3):
    try:
     result=request(BASE,{'start':a.start,'end':a.end,'codes':batch,'retry':a.retry_incomplete});break
    except (urllib.error.URLError,TimeoutError):
     if attempt==2:report['state']='interrupted_network';save(report);raise
     time.sleep(10)
   # Do not blast subsequent batches into a reported provider-wide rate limit.
   pause=max((r.get('retry_after') or 0 for r in result['items']),default=0)
   while pause>0:
    step=min(pause,30);time.sleep(step);pause-=step
   report['processed_this_run']+=len(batch);report['pending']=max(0,len(todo)-report['processed_this_run']);report['updated_at']=datetime.now().astimezone().isoformat()
   current=request(url);report['counts']=current['counts'];report['checked']=current['checked'];save(report)
   print(json.dumps({k:report[k] for k in ['updated_at','processed_this_run','pending','counts']},ensure_ascii=False),flush=True)
  current=request(url);report.update(state='complete' if sum(current['counts'].get(k,0) for k in ('complete','not_applicable'))==len(current['stocks']) else 'finished_with_gaps',counts=current['counts'],checked=current['checked'],items=current['items'],finished_at=datetime.now().astimezone().isoformat());save(report)
  print(json.dumps({k:report[k] for k in ['state','counts','checked']},ensure_ascii=False),flush=True)
if __name__=='__main__':main()
