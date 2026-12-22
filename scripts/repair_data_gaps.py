"""Audit daily/minute gaps and submit bounded repairs through the shared collector.
No vendor credentials, direct vendor requests, rewritten signals, or synthetic bars.
"""
import argparse,json,re,time,urllib.request
from datetime import datetime,date,timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
ROOT=Path(__file__).resolve().parents[1]
BASE='http://127.0.0.1:8899/api/workbench'
SH=ZoneInfo('Asia/Shanghai')

def request(path,body=None):
 data=json.dumps(body).encode() if body is not None else None
 req=urllib.request.Request(BASE+path,data=data,headers={'Content-Type':'application/json'})
 with urllib.request.urlopen(req,timeout=45) as response:return json.load(response)

def minute_slots(day,now):
 end=now.strftime('%H:%M') if day==now.date().isoformat() else '15:00'
 return [f'{m//60:02d}:{m%60:02d}' for start,stop in [(575,690),(785,900)] for m in range(start,stop+1,5) if f'{m//60:02d}:{m%60:02d}'<=end]

def gaps(day,daily,minute,now):
 result=[]
 cov=daily.get('coverage') or {}
 if cov.get('status')!='ready':
  result.append({'stage':'history','missing_count':len(cov.get('missing') or []),'reason':'日线或交易日历覆盖待补齐'})
 expected=set(minute_slots(day,now));present={str(b.get('time',''))[:5] for b in minute.get('items',[])}
 missing=sorted(expected-present)
 if missing:result.append({'stage':'intraday','missing_count':len(missing),'reason':'已完成5分钟K线缺失','missing_times':missing})
 return result

def main():
 ap=argparse.ArgumentParser(description=__doc__)
 ap.add_argument('--date',default=datetime.now(SH).date().isoformat());ap.add_argument('--codes',default='')
 ap.add_argument('--kind',choices=['all','daily','minute'],default='all');ap.add_argument('--limit',type=int,default=20)
 ap.add_argument('--max-jobs',type=int,default=2);ap.add_argument('--apply',action='store_true');args=ap.parse_args()
 day=date.fromisoformat(args.date).isoformat();now=datetime.now(SH)
 if day>now.date().isoformat():ap.error('Cannot collect a future date')
 if not 1<=args.limit<=100 or not 1<=args.max_jobs<=10:ap.error('limit must be 1..100; max-jobs 1..10')
 out=ROOT/'data/research'/f'data_repair_{day}.json';out.parent.mkdir(parents=True,exist_ok=True)
 # Serialize this script only. Actual jobs also use the backend global collector lock.
 import fcntl
 with (out.parent/'data_repair.lock').open('w') as lock:
  try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:raise SystemExit('Another repair audit is running')
  screen=request('/screen?day='+day);report={'day':day,'checked_at':now.isoformat(),'apply':args.apply,'checks':[],'jobs':[],'remaining':[],'state':'auditing'}
  def save():
   temp=out.with_suffix('.tmp');temp.write_text(json.dumps(report,ensure_ascii=False,indent=2));temp.replace(out)
  if not screen.get('is_trade_day'):
   report['state']='closed_or_calendar_unknown';save();print(report['state']);return
  if args.codes:codes=[c.strip() for c in args.codes.split(',')]
  else:
   desk=request('/execution-desk?day='+day)
   codes=[r['code'] for r in desk.get('items',[])]+[r['code'] for r in (desk.get('funnel') or {}).get('decisions',[])]+[r['code'] for r in screen.get('rows',[])]
  codes=list(dict.fromkeys(codes))[:args.limit]
  if any(not re.fullmatch(r'\d{6}',c) for c in codes):ap.error('Codes must be six digits')
  def inspect(code):
   daily=request('/history/'+code+'?day='+day) if args.kind!='minute' else {'coverage':{'status':'ready'}}
   minute=request('/intraday/'+code+'?day='+day) if args.kind!='daily' else {'items':[{'time':t} for t in minute_slots(day,now)]}
   return gaps(day,daily,minute,now)
  for code in codes:
   report['checks'].append({'code':code,'gaps':inspect(code)});save()
  report['remaining']=report['checks'];report['state']='audit_complete';save()
  if args.apply:
   # Repair traffic must not compete with the morning selection/confirmation window.
   hm=datetime.now(SH).strftime('%H:%M')
   session=request('/session')
   if session.get('is_trade_day') and '09:15'<=hm<'10:00':
    report['state']='deferred_for_opening';save();print(report['state']);return
   for stage in ('history','intraday'):
    selected=[r['code'] for r in report['checks'] if any(g['stage']==stage for g in r['gaps'])]
    for offset in range(0,len(selected),20):
     if len(report['jobs'])>=args.max_jobs:break
     started=request('/collect',{'day':day,'stage':stage,'codes':selected[offset:offset+20]})
     wait_until=time.monotonic()+60
     while not started.get('ok') and time.monotonic()<wait_until:
      time.sleep(3)
      started=request('/collect',{'day':day,'stage':stage,'codes':selected[offset:offset+20]})
     if not started.get('ok'):
      report['state']='collector_busy';save();print(report['state']);return
     job={'id':started['job_id'],'stage':stage,'codes':selected[offset:offset+20],'status':'running'};report['jobs'].append(job);save()
     deadline=time.monotonic()+240
     while time.monotonic()<deadline:
      status=request('/jobs/'+job['id']);job['status']=status['status'];save()
      if status['status']!='running':break
      time.sleep(2)
     if job['status']=='running':
      report['state']='job_still_running';save();print(report['state']);return
   report['remaining']=[{'code':code,'gaps':inspect(code)} for code in codes]
   report['state']='checked_after_repair';save()
  print(json.dumps({'state':report['state'],'checked':len(codes),'submitted_jobs':len(report['jobs']),'remaining_stocks':sum(bool(r['gaps']) for r in report['remaining']),'report':str(out)},ensure_ascii=False))
if __name__=='__main__':main()
