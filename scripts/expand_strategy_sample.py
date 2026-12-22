"""Broad daily census plus deterministic stratified minute reconstruction, read-only sources."""
import argparse,csv,io,json,sqlite3,zipfile,hashlib,sys,asyncio
from pathlib import Path
from collections import Counter,defaultdict
from datetime import datetime,date
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'));sys.path.insert(0,str(ROOT/'scripts'))
from iterate_sample_strategy import good,outcome
from iterate_limit_lhb import normalize,positive_net
from app.services.strategy_evidence import metrics
from app.services.entry_quality import features,accepts
from app.services.archive_minutes import normalize as normalize_minutes
HOLDS=(1,2,3,5,10)
VERSION='expanded-universe-v1'

def board(code):
 return '创业板' if code.startswith(('300','301')) else '科创板' if code.startswith('688') else '原中小板' if code.startswith(('002','003')) else '主板' if code.startswith(('000','001','600','601','603','605')) else None

def calendar_read(path):
 raw=json.loads(path.read_text());raw=[x for group in raw for x in group] if raw and isinstance(raw[0],list) else raw
 return sorted({d[:4]+'-'+d[4:6]+'-'+d[6:8] if '-' not in d else d[:10] for d in raw})

def pick_stratified(rows,n):
 groups=defaultdict(list)
 for r in rows:groups[r['board']].append(r)
 return [r for k in sorted(groups) for r in sorted(groups[k],key=lambda r:hashlib.sha256((VERSION+r['day']+r['code']).encode()).hexdigest())[:n]]

def first_five(day,items):
 # 09:30 is the auction print. Aggregate the five completed continuous-auction minutes 09:31–09:35.
 bars={b['time']:b for b in items};times=[f'09:{i:02d}' for i in range(31,36)]
 if any(t not in bars for t in times):return []
 bs=[bars[t] for t in times]
 return [{'t':day+' 09:35:00','o':bs[0]['open'],'c':bs[-1]['close'],'h':max(b['high'] for b in bs),'l':min(b['low'] for b in bs),'v':sum(b['volume'] or 0 for b in bs),'sf':0}]

def daily_path(bars,day,future,hold,end,code):
 needed=future[:hold+1]
 if len(needed)!=hold+1 or needed[-1]>end:return {'status':'pending'}
 rows=[bars.get(d) for d in needed]
 if not all(good(b) for b in rows):return {'status':'missing'}
 entry=rows[0]['o'];gap=entry/bars[day]['c']-1
 if not -.02<=gap<=.04 or rows[0]['h']==rows[0]['l']:return {'status':'entry_filtered'}
 last=rows[-1];limit=.195 if code.startswith(('300','301','688')) else .095
 if last['h']==last['l'] or last['c']/rows[-2]['c']-1<=-limit:return {'status':'blocked_proxy'}
 return {'status':'reference','net_pct':round((last['c']/entry-1)*100-.4,4),'entry_day':needed[0],'exit_day':needed[-1]}

def raw_exit(bars,day,entry,days,hold,end,code):
 after=[d for d in days if d>day];needed=[day]+after[:hold]
 if len(needed)!=hold+1 or needed[-1]>end:return {'status':'pending'}
 rows=[bars.get(d) for d in needed]
 if not all(good(r) for r in rows):return {'status':'missing'}
 for prev,b in zip(rows,rows[1:]):
  # Raw-price continuity: prev close reconstructed from reported daily price change.
  if b.get('pc') is None or abs(b['pc']-prev['c'])>.021:return {'status':'adjustment_gap'}
 last=rows[-1]
 if last['h']==last['l'] or last.get('pct',0)<=(-19.5 if code.startswith(('300','301','688')) else -9.5):return {'status':'blocked_proxy'}
 return {'status':'reference','net_pct':round((last['c']/entry-1)*100-.4,4),'exit_day':needed[-1]}

def summary(records):
 out=[]
 for split in ('2025','2026'):
  for b in ('全部','主板','原中小板','创业板','科创板'):
   for group in ('all_limits','lhb_positive','lhb_lowboard'):
    cohort=[r for r in records if r['day'].startswith(split) and (b=='全部' or r['board']==b) and (group=='all_limits' or r['positive_lhb'] and (group!='lhb_lowboard' or r.get('height') in (1,2)))]
    for h in HOLDS:
     paths=[r['paths'][str(h)] for r in cohort];valid=[p['net_pct'] for p in paths if p['status']=='reference']
     out.append(dict(year=split,board=b,group=group,hold=h,signals=len(cohort),**metrics(valid),statuses=dict(Counter(p['status'] for p in paths))))
 return out

async def main(args):
 warehouse=Path.home()/'.local/share/guanmai/warehouse';old=warehouse/'legacy';pools={};invalid=Counter();sources=[]
 for name in ('market_cache_cold.db','market_cache_backup.db','market_cache.db'):
  p=old/name;c=sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row
  sources.append({'name':name,'bytes':p.stat().st_size,'mtime':p.stat().st_mtime_ns})
  for table in ('stock_limit_history','stock_limit_pool_review'):
   for r in c.execute(f"SELECT * FROM {table} WHERE trade_date BETWEEN ? AND ? AND limit_type='ZT'",(args.start,args.end)):
    r=dict(r);code=normalize(r['code'])
    if not code or not board(code) or any(k in str(r['name']).upper() for k in ('ST','退')):invalid['invalid_or_excluded_identity']+=1;continue
    key=(r['trade_date'],code)
    if key in pools:invalid['deduplicated_pool_rows']+=1;continue
    pools[key]={'day':r['trade_date'],'code':code,'name':r['name'],'board':board(code),'sector':r.get('sector') or '未知','height':r.get('board_count'),'source':name+':'+table}
  c.close()
 # Latest dated stock pools extend the requested range without inventing the uncovered months.
 from sqlalchemy import text
 from app.database import engine
 from app.liangmai.parsing import records
 from app.services.workbench import code_of
 async with engine.connect() as c:
  pg=(await c.execute(text("SELECT trade_date,payload FROM wb_evidence WHERE api='stockpool_limit_up' AND status IN ('ready','local') AND trade_date BETWEEN :start AND :end"),{'start':args.start,'end':args.end})).mappings().all()
 for packet in pg:
  for r in records(packet['payload']):
   code=code_of(r)
   if not code or not board(code) or any(k in str(r.get('mc','')).upper() for k in ('ST','退')):continue
   pools.setdefault((packet['trade_date'],code),{'day':packet['trade_date'],'code':code,'name':r.get('mc') or code,'board':board(code),'sector':r.get('hy') or '未知','height':r.get('lbc'),'source':'wb_evidence'})
 await engine.dispose()
 lhb=defaultdict(list)
 c=sqlite3.connect((old/'market_cache.db').resolve().as_uri()+'?mode=ro',uri=True)
 for d,code,net in c.execute('SELECT trade_date,code,lh_net_amt FROM lhb_archive WHERE trade_date BETWEEN ? AND ?',(args.start,args.end)):
  code=normalize(code)
  if code:lhb[(d,code)].append(net)
 c.close()
 lhb_days={d for d,c in lhb}
 days=calendar_read(ROOT/'data/research/trade_calendar_for_research.json');ix={d:i for i,d in enumerate(days)}
 daily=sqlite3.connect((warehouse/'daily_unified.sqlite3').resolve().as_uri()+'?mode=ro',uri=True);cache={};daily_rows=[];sourcehash=hashlib.sha256()
 for j,((day,code),r) in enumerate(sorted(pools.items())):
  if day not in ix:invalid['no_calendar']+=1;continue
  if code not in cache:
   p=daily.execute("SELECT payload FROM series WHERE code=? AND adjustment='f'",(code,)).fetchone();cache[code]={b['t']:b for b in json.loads(p[0])} if p else {};sourcehash.update(code.encode()+(p[0].encode() if p else b''))
  bars=cache[code];b=bars.get(day);r['positive_lhb']=positive_net(lhb.get((day,code),[])) is not None;r['lhb_records']=len(lhb.get((day,code),[]));r['lhb_coverage']='reported' if r['lhb_records'] else 'not_in_archive_on_covered_day' if day in lhb_days else 'date_missing'
  if not good(b):status='missing_signal_daily'
  elif not isinstance(b.get('a'),(float,int)) or b['a']<1e8:status='low_or_missing_amount'
  elif b['h']==b['l']:status='signal_one_price'
  else:status=None
  paths={str(h):{'status':status} if status else daily_path(bars,day,days[ix[day]+1:],h,args.end,code) for h in HOLDS}
  daily_rows.append({**r,'paths':paths})
  if j%3000==0:print('daily',j,'of',len(pools),flush=True)
 groups=defaultdict(list)
 for r in daily_rows:
  if all(p['status'] not in ('missing_signal_daily','low_or_missing_amount','signal_one_price') for p in r['paths'].values()):groups[r['day']].append(r)
 sampled=[r for day,rs in sorted(groups.items()) for r in pick_stratified(rs,args.per_board)]
 rawzip=zipfile.ZipFile(args.archive/'A股数据_zip/daily.zip');members={n.split('_')[0]:n for n in rawzip.namelist()};rawcache={};minute_rows=[];archivefiles=[]
 def rawdaily(code):
  if code in rawcache:return rawcache[code]
  rows={}
  if code in members:
   with rawzip.open(members[code]) as f:
    for r in csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig')):
     d=r['日期']
     if not args.start<=d<=args.end:continue
     try:
      b={k:float(r[v]) for k,v in [('o','开盘'),('h','最高'),('l','最低'),('c','收盘')]};b['pc']=round(b['c']-float(r['涨跌额']),4);b['pct']=float(r['涨跌幅']);rows[d]=b
     except (ValueError,TypeError):continue
  rawcache[code]=rows;return rows
 byentry=defaultdict(list)
 for r in sampled:
  pos=ix[r['day']]
  if pos+1<len(days):byentry[days[pos+1]].append(r)
 for n,(day,rs) in enumerate(sorted(byentry.items())):
  p=args.archive/'A股分钟数据/A股_分时数据_沪深/1分钟_按月归档'/day[:7]/(day.replace('-','')+'_1min.zip')
  archive_error=False
  try:z=zipfile.ZipFile(p) if p.exists() else None
  except (zipfile.BadZipFile,OSError):z=None;archive_error=True
  names={Path(k).name:k for k in z.namelist()} if z else {}
  if z:archivefiles.append({'name':p.name,'bytes':p.stat().st_size,'mtime':p.stat().st_mtime_ns})
  for r in rs:
   result={'signal_day':r['day'],'day':day,'code':r['code'],'name':r['name'],'board':r['board'],'sector':r['sector'],'positive_lhb':r['positive_lhb'],'state':'corrupt_archive' if archive_error else 'missing_archive','paths':{}}
   code=r['code'];name=('sh' if code.startswith('6') else 'sz')+code+'.csv'
   if name in names:
    try:
     with z.open(names[name]) as f:raw=list(csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig')))
    except (zipfile.BadZipFile,OSError,UnicodeError,EOFError):
     result['state']='corrupt_archive';minute_rows.append(result);continue
    packet=normalize_minutes(raw,code,day);items=packet['items'];bmap={b['time']:b for b in items};bs=first_five(day,items);entry=bmap.get('09:41');ds=rawdaily(code);b=ds.get(day)
    if packet['invalid_rows'] or packet['duplicate_conflict']:result['state']='invalid_minute'
    elif not bs or not entry:result['state']='missing_decision_minutes'
    elif not good(b) or any(x['low']<b['l']-.021 or x['high']>b['h']+.021 for x in items):result['state']='minute_daily_mismatch'
    elif entry['high']==entry['low']:result['state']='single_price_entry'
    else:
     result.update(state='reconstructed',entry_price=entry['open'],entry_time='09:41分钟开盘参考（09:40后）',features=features(day,bs,None))
     result['filters']={k:accepts(result['features'],k) for k in ('baseline','close70','surge3')}
     result['paths']={str(h):raw_exit(ds,day,entry['open'],days,h,args.end,code) for h in HOLDS}
   minute_rows.append(result)
  if z:z.close()
  if n%15==0:print('minute',n+1,'/',len(byentry),'samples',len(minute_rows),flush=True)
 rawzip.close()
 minute_summary=[]
 for year in ('2025','2026'):
  for b in ('全部','主板','原中小板','创业板','科创板'):
   cohort=[r for r in minute_rows if r['day'].startswith(year) and (b=='全部' or r['board']==b) and r['state']=='reconstructed']
   for rule in ('baseline','close70','surge3'):
    for h in HOLDS:
     base=[r for r in cohort if r['filters']['baseline']];kept=[r for r in base if r['filters'][rule]];removed=[r['paths'][str(h)] for r in base if not r['filters'][rule]];paths=[r['paths'][str(h)] for r in kept]
     minute_summary.append(dict(year=year,board=b,rule=rule,hold=h,signals=len(kept),**metrics([p['net_pct'] for p in paths if p['status']=='reference']),statuses=dict(Counter(p['status'] for p in paths)),removed_winners=sum(p['status']=='reference' and p['net_pct']>0 for p in removed),removed_losers=sum(p['status']=='reference' and p['net_pct']<=0 for p in removed)))
 months=sorted({d[:7] for d in days if args.start<=d<=args.end});monthly=[]
 for month in months:
  rs=[r for r in daily_rows if r['day'].startswith(month)];ms=[r for r in minute_rows if r['day'].startswith(month)]
  values=[r['paths']['1']['net_pct'] for r in rs if r['paths']['1']['status']=='reference']
  monthly.append({'t1_metrics':metrics(values),'month':month,'expected_sessions':sum(d.startswith(month) and args.start<=d<=args.end for d in days),'pool_sessions':len({r['day'] for r in rs}),'stock_days':len(rs),'minute_selected':len(ms),'minute_reconstructed':sum(r['state']=='reconstructed' for r in ms)})
 report={'version':VERSION,'generated_at':datetime.now().astimezone().isoformat(),'requested_start':args.start,'requested_end':args.end,'per_board_per_signal_day':args.per_board,
  'coverage':{'stock_days':len(daily_rows),'unique_codes':len({r['code'] for r in daily_rows}),'signal_sessions':len({r['day'] for r in daily_rows}),'minute_selected':len(minute_rows),'minute_reconstructed':sum(r['state']=='reconstructed' for r in minute_rows),'minute_unique_codes':len({r['code'] for r in minute_rows if r['state']=='reconstructed'}),'minute_sessions':len({r['day'] for r in minute_rows if r['state']=='reconstructed'}),'minute_states':dict(Counter(r['state'] for r in minute_rows))},
  'monthly':monthly,'daily_summary':summary(daily_rows),'minute_summary':minute_summary,'daily_trades':daily_rows,'minute_trades':minute_rows,'excluded':dict(invalid),'sources':sources,'minute_archives':archivefiles,'daily_sha256':sourcehash.hexdigest(),'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
  'automatic_activation':False,'limitations':['每日全涨停档案去重，不限制前三名；不是全部上市股票，也不要求龙虎榜必须存在，未上榜与数据缺失仍需区分。','分钟样本按信号日×板块固定哈希取样，每组最多指定数量；不按后来涨跌或分钟可用性补位。','原中小板单列仅为统计分层，不代表独立交易制度。当前前复权日线含存续与版本偏差。','分钟按09:31—09:35五根已完成1分钟线合成承接，09:41分钟开盘作09:40后参考；档案标签口径与量脉五分钟不能宣称完全一致。','分钟只重建个股条件，缺完整当时市场情绪和竞价委托额，不是综合策略实盘回放。','分钟与日线使用不复权价格并核对区间及前收连续性；日线组使用统一前复权数据，两组不可混算。','全部收益为独立价格参考，假设往返成本0.4个百分点；无组合资金/整手/真实涨跌停成交验证，疑似阻塞与缺失不算零收益。','报告按年、月份和板块分组，已看过历史不是新的样本外验证；不自动挑最高胜率替换策略。']}
 out=ROOT/'data/research/expanded_strategy_sample.json';archive=out.parent/'expanded_runs';archive.mkdir(exist_ok=True);data=json.dumps(report,ensure_ascii=False,indent=2);(archive/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_text(data);tmp=out.with_suffix('.tmp');tmp.write_text(data);tmp.replace(out)
 print(json.dumps(report['coverage'],ensure_ascii=False),flush=True)
if __name__=='__main__':
 ap=argparse.ArgumentParser();ap.add_argument('--start',default='2025-01-01');ap.add_argument('--end',default='2026-10-09');ap.add_argument('--per-board',type=int,default=5);ap.add_argument('--archive',type=Path,default=Path('/srv/guanmai/market/stock'));args=ap.parse_args();asyncio.run(main(args))
