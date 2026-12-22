"""Cross-check unresolved daily ranges against company profiles; never invent bars."""
import argparse,json,urllib.request,concurrent.futures
from datetime import datetime
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.services import daily_warehouse as dw
BASE='http://127.0.0.1:8899/api/workbench/'
def request(route,body=None):
 req=urllib.request.Request(BASE+route,data=json.dumps(body).encode() if body else None,headers={'Content-Type':'application/json'})
 with urllib.request.urlopen(req,timeout=150) as r:return json.load(r)
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--start',required=True);ap.add_argument('--end',required=True);args=ap.parse_args()
 meta=request('daily-backfill?start='+args.start+'&end='+args.end)
 unresolved=[r for r in meta['items'] if r['status'] not in ('complete','not_applicable')]
 out=ROOT/'data/research'/f'listing_gap_audit_{args.start}_{args.end}.json'
 report={'start':args.start,'end':args.end,'state':'running','total':len(unresolved),'items':[]}
 def save():
  report['updated_at']=datetime.now().astimezone().isoformat()
  tmp=out.with_suffix('.tmp');tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2));tmp.replace(out)
 def audit(row):
  code=row['code']
  try:
   reply=request('data-query',{'api':'corp_profile','params':{'ts_code':code},'refresh':True})
   profiles=reply.get('rows',[])
   listing=dw.source_date(profiles[0].get('ldate')) if reply.get('status')=='ready' and len(profiles)==1 else None
   result={'code':code,'profile_status':reply.get('status'),'listing_date':listing,'outcome':'unverified'}
   if listing:
    with dw.connect() as c:series=c.execute('SELECT payload FROM series WHERE code=?',(code,)).fetchone()
    bars=json.loads(series['payload']) if series else []
    if any(b['t']<listing for b in bars):
     result.update(outcome='listing_date_conflict',first_bar=min(b['t'] for b in bars))
    else:
     checked=dw.apply_listing(dw.inspect(bars,meta['sessions'],args.start,args.end),listing)
     if checked['status'] in ('complete','not_applicable'):
      checked['listing_check']={'api':'corp_profile','code':code,'listing_date':listing}
      dw.persist(code,args.start,args.end,checked)
      result['outcome']=checked['status']
   return result
  except Exception as exc:return {'code':code,'outcome':'request_failed','error_type':type(exc).__name__}
 save()
 with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
  for result in pool.map(audit,unresolved):
   report['items'].append(result);save();print(json.dumps(result,ensure_ascii=False),flush=True)
 report['state']='finished';save()
 # Refresh the existing coverage report without launching another vendor fetch.
 coverage=out.parent/f'market_daily_{args.start}_{args.end}.json'
 if coverage.exists():
  d=json.loads(coverage.read_text());s=dw.status(args.start,args.end)
  d.update(s);d['updated_at']=report['updated_at']
  d['state']='complete' if sum(s['counts'].get(k,0) for k in ('complete','not_applicable'))==len(meta['stocks']) else 'finished_with_gaps'
  tmp=coverage.with_suffix('.tmp');tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2));tmp.replace(coverage)
if __name__=='__main__':main()
