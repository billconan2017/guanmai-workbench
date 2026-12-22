"""Read frozen batches and audit rejected candidates without altering live signals.
Run with the project venv: python scripts/audit_rejections.py YYYY-MM-DD.
Reads local runtime credentials privately; output remains in ignored data/research.
"""
import os,sys,json,asyncio
from pathlib import Path
from datetime import datetime
from dotenv import dotenv_values
ROOT=Path(__file__).resolve().parents[1]
os.environ.update({k:v for k,v in dotenv_values(Path.home()/'.config/guanmai/runtime.env').items() if v is not None})
sys.path.insert(0,str(ROOT/'backend'))
import asyncpg
from app.liangmai.client import LiangmaiClient
from app.liangmai.parsing import records,number,source_date,snapshot_records
from app.services.workbench import score_short,code_of
from app.services.intraday_chart import chart_data,previous_close_for
from app.services.data_evidence import SH
DAY=sys.argv[1] if len(sys.argv)>1 else datetime.now(SH).date().isoformat();datetime.strptime(DAY,'%Y-%m-%d');OUT=ROOT/('data/research/rejection_audit_'+DAY.replace('-','')+'.json')
async def main():
 conn=await asyncpg.connect(host=os.environ.get('GUANMAI_STATE',str(Path.home()/'.local/share/guanmai/postgres'))+'/socket',port=int(os.environ.get('PG_PORT','55440')),user=os.environ.get('PG_USER') or os.environ['USER'],database=os.environ.get('PG_DATABASE','postgres'))
 def dec(v):return json.loads(v) if isinstance(v,str) else v
 pre=dec(await conn.fetchval("SELECT payload FROM wb_paper_batches WHERE trade_date=$1 AND phase='pre'",DAY))
 if not pre:raise SystemExit('No frozen premarket batch for '+DAY)
 prior=dec(await conn.fetchval("SELECT payload FROM wb_paper_batches WHERE trade_date=$1 AND phase='review'",pre['previous_date']))
 arc=await conn.fetchrow("SELECT payload,fetched_at FROM wb_evidence_history WHERE trade_date=$1 AND api='auction_morning_grab_amount' AND fetched_at <= (SELECT created_at FROM wb_paper_batches WHERE trade_date=$1 AND phase='pre') ORDER BY fetched_at DESC LIMIT 1",DAY)
 if not prior or not arc:raise SystemExit('Missing frozen previous pool or pre-freeze auction evidence')
 auction=records(dec(arc['payload']));indexed={code_of(r):r for r in auction}
 events=[dict(x) for x in await conn.fetch("SELECT s.code,e.kind,e.payload,e.created_at FROM wb_paper_events e JOIN wb_paper_signals s ON e.signal_id=s.id WHERE s.trade_date=$1",DAY)]
 for e in events:e['payload']=dec(e['payload']);e['created_at']=e['created_at'].astimezone(SH).isoformat()
 ev={r['api']:{'status':r['status'],'payload':dec(r['payload'])} for r in await conn.fetch('SELECT api,status,payload FROM wb_evidence WHERE trade_date=$1',DAY)}
 jobs=[dict(x) for x in await conn.fetch("SELECT api,status,row_count,fetched_at,payload FROM wb_evidence_history WHERE trade_date=$1 AND api LIKE 'paper_live_limits:%' ORDER BY fetched_at",DAY)]
 for j in jobs:j['payload']=dec(j['payload']);j['fetched_at']=j['fetched_at'].astimezone(SH).isoformat()
 await conn.close()
 report={'as_of':datetime.now(SH).isoformat(),'day':DAY,'calendar':sorted({source_date(d) for d in ev.get('basic_trade_calendar',{}).get('payload',[]) if source_date(d)}),'auction_rows':len(auction),'auction_fetched_at':arc['fetched_at'].astimezone(SH).isoformat(),'events':events,'limit_attempts':jobs,'items':[],'complete':False,'note':'盘中事后复核，非可成交收益；当日买入不能当日卖出，不改写冻结名单。'}
 candidates={r['code']:r for r in prior['rows']}
 for s in pre['signals']:candidates.setdefault(s['row']['code'],s['row'])
 OUT.parent.mkdir(parents=True,exist_ok=True)
 def save():OUT.write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str))
 for code,r in candidates.items():
  a=indexed.get(code);why=[];score=None
  if not a:why=['竞价排行未覆盖']
  else:
   pct=number(a.get('qczf'));fs=score_short({'auction_amount':number(a.get('qccje')),'auction_pct':pct,'auction_order':number(a.get('qcwtje'))},'pre')
   if source_date(a.get('time'))!=DAY:why.append('日期不匹配')
   if pct is None:why.append('竞价涨幅缺失')
   elif pct<1:why.append('竞价涨幅低于1%')
   elif pct>8:why.append('竞价涨幅超过8%')
   if any(f['points'] is None for f in fs):why.append('评分字段缺失')
   else:
    score=round(sum(f['points'] for f in fs),1)
    if score<60:why.append('竞价评分低于60')
  report['items'].append({'code':code,'name':r['name'],'in_observation':code in {x['code'] for x in prior['rows']},'auction_reason':why or ['竞价通过'],'auction_pct':number(a.get('qczf')) if a else None,'auction_score':score})
 print('auction_rows',len(auction),'classification',[(r['name'],r['auction_reason']) for r in report['items']],flush=True);save()
 client=LiangmaiClient();await client.connect();sem=asyncio.Semaphore(2);cutoff=min(DAY.replace('-','')+'150000',datetime.now(SH).strftime('%Y%m%d%H%M%S'))
 async def fetch(r):
  async with sem:
   code=r['code'];resp=await client.call('kline_history',{'full_code':code,'interval':'5','cq':'n','st':DAY.replace('-','')+'093000','et':cutoff,'lt':60})
   bars=chart_data(DAY,resp.get('data'))['items'] if resp.get('ok') else []
   baseline=previous_close_for(ev,code,DAY)
   q=None
   if baseline is None and DAY==datetime.now(SH).date().isoformat():
    q=await client.call('market_quote',{'ts_code':code})
    if isinstance(q.get('data'),dict):q={**q,'data':[{**q['data'],'dm':code}]}
    baseline=previous_close_for({'market_quote:'+code:{'status':'ready' if q.get('ok') else 'error','payload':q.get('data')}},code,DAY)
   r.update(raw_minute=resp.get('data'),bars=bars,previous_close=baseline,minute_ok=resp.get('ok'),quote_ok=q.get('ok') if q else None)
   now=datetime.now(SH);today=now.date().isoformat()
   complete=[d for d in report['calendar'] if d<today or d==today and now.strftime('%H:%M')>='15:05']
   asof=max(complete,default=None)
   if asof and DAY<=asof:
    daily=await client.call('kline_history',{'full_code':code,'interval':'d','cq':'n','st':DAY.replace('-',''),'et':asof.replace('-',''),'lt':30})
    stops=await client.call('kline_stop_price_history',{'full_code':code,'st':DAY.replace('-',''),'et':asof.replace('-',''),'lt':30})
    r.update(daily_bars=records(daily.get('data')) if daily.get('ok') else [],limits=records(stops.get('data')) if stops.get('ok') else [],daily_ok=daily.get('ok'),limits_ok=stops.get('ok'),exit_data_asof=asof)

   def pct(x,y):return round((x/y-1)*100,3) if x is not None and y and y>0 else None
   first=next((b for b in bars if b['time']=='09:35'),None);entry=next((b for b in bars if b['time']=='09:45'),None);last=bars[-1] if bars else None
   r.update(gate='confirmed' if first and first['c']>first['o'] else 'rejected' if first else 'unknown',open=first['o'] if first else None,last_time=last['time'] if last else None,last_price=last['c'] if last else None,last_pct=pct(last['c'],baseline) if last else None,change_from_open=pct(last['c'],first['o']) if last and first else None,change_from_0940=pct(last['c'],entry['o']) if last and entry else None)
   save();print('checked',r['code'],r['name'],r['gate'],r['last_time'],r['last_pct'],flush=True)
 try:await asyncio.gather(*(fetch(r) for r in report['items']))
 finally:await client.close()
 report['complete']=True;report['completed_at']=datetime.now(SH).isoformat();save()
 print('SAVED',OUT,flush=True)
asyncio.run(main())
