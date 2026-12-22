"""Resumable whole-market daily snapshots, sharing the live client's rate limit."""
import asyncio,json,os,re,sqlite3
from pathlib import Path
from contextlib import closing
from datetime import date,datetime,timedelta
from app.liangmai.client import liangmai
from app.liangmai.parsing import records,source_date,number
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar
from app.services import workbench as wb
from app.database import engine
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

ROOT=Path(os.environ.get('GUANMAI_DAILY_ROOT',str(Path.home()/'.local/share/guanmai/warehouse')))
SEMAPHORE=asyncio.Semaphore(4)
BATCH_LOCK=asyncio.Lock()

def connect():
 ROOT.mkdir(parents=True,exist_ok=True,mode=0o700);p=ROOT/'daily_unified.sqlite3'
 fd=os.open(p,os.O_CREAT|os.O_RDWR,0o600);os.close(fd)
 c=sqlite3.connect(p,timeout=20);c.row_factory=sqlite3.Row
 c.execute('PRAGMA journal_mode=WAL')
 c.execute('CREATE TABLE IF NOT EXISTS series(code TEXT PRIMARY KEY, adjustment TEXT NOT NULL, fetched_at TEXT, endpoint TEXT, payload TEXT NOT NULL)')
 c.execute('CREATE TABLE IF NOT EXISTS series_windows(id INTEGER PRIMARY KEY,code TEXT NOT NULL, fetched_at TEXT, endpoint TEXT,payload TEXT NOT NULL)')
 c.execute('CREATE INDEX IF NOT EXISTS series_windows_code ON series_windows(code)')
 c.execute('CREATE TABLE IF NOT EXISTS checks(start TEXT,end TEXT,code TEXT,status TEXT,detail TEXT,checked_at TEXT,PRIMARY KEY(start,end,code))')
 return c

def inspect(payload,sessions,start,end):
 bars={};suspended=set();invalid=[];conflicts=[]
 for row in records(payload):
  d=source_date(row.get('t'))
  if not d or d>end:continue
  values={k:number(row.get(k)) for k in ('o','h','l','c','v','a','pc')}
  if number(row.get('sf'))==1 and all(values[k] is not None and values[k]==0 for k in ('o','h','l','c')):
   suspended.add(d);continue
  valid=all(values[k] is not None and values[k]>0 for k in ('o','h','l','c')) and values['l']<=min(values['o'],values['c'])<=max(values['o'],values['c'])<=values['h']
  valid=valid and all(values[k] is not None and values[k]>=0 for k in ('v','a'))
  if not valid:
   if d>=start:invalid.append(d)
   continue
  bar={'t':d,**values,'sf':number(row.get('sf'))}
  if d in bars and bars[d]!=bar:conflicts.append(d)
  bars[d]=bar
  if bar['sf']==1:suspended.add(d)
 expected={d for d in sessions if start<=d<=end};missing=sorted(expected-set(bars)-suspended)
 return {'items':[] if conflicts else [bars[d] for d in sorted(bars)],'missing':missing,'expected':len(expected),
         'present':len(expected&set(bars)),'suspended':sorted(expected&suspended),'invalid_dates':sorted(set(invalid)),
         'conflict_dates':sorted(set(conflicts)),'status':'conflict' if conflicts else 'invalid' if invalid else 'complete' if expected and not missing else 'partial' if bars or suspended else 'empty'}

def apply_listing(result, listing_date):
    """Exclude pre-IPO dates only from verified metadata, never infer from first bar."""
    listing=source_date(listing_date)
    if not listing or any(b['t']<listing for b in result['items']):return result
    removed=[d for d in result['missing'] if d<listing]
    if not removed:return result
    result={**result,'listing_date':listing,'pre_listing':removed,
            'missing':[d for d in result['missing'] if d>=listing]}
    if not result['missing'] and not result['invalid_dates'] and not result['conflict_dates']:
        result['status']='complete' if result['items'] or result['suspended'] else 'not_applicable'
    return result

def apply_ipo_calendar(result, item, end, instrument_new=False):
    """A verified offering/payment date bounds listing; unknown dates alone do not."""
    fields={str(k).lower():v for k,v in item.items()}
    listing=source_date(fields.get('ssrq'))
    if listing:return apply_listing(result,listing)
    subscribed=source_date(fields.get('sgrq'));payment=source_date(fields.get('zqjkrq'))
    if (not instrument_new or not subscribed or not payment or subscribed>payment
        or payment<=end or result['items'] or result['suspended']
        or result['invalid_dates'] or result['conflict_dates']
        or len(result['missing'])!=result['expected']):return result
    return {**result,'status':'not_applicable','pre_listing':result['missing'],'missing':[],
            'listing_pending':True,'listing_check':{'api':'basic_ipo_calendar',
            'subscription_date':subscribed,'payment_date':payment,'listing_date':None,
            'instrument_status':'新股'}}

def snapshot_rows(connection, code):
 """Read full revisions separately, including warehouses created before windows existed."""
 rows=connection.execute('SELECT NULL AS id,payload,endpoint,fetched_at FROM series WHERE code=?',(code,)).fetchall()
 if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_windows'").fetchone():
  rows+=connection.execute('SELECT id,payload,endpoint,fetched_at FROM series_windows WHERE code=?',(code,)).fetchall()
 return rows


def _no_daily_history(db, code, end):
    # A second window, even when absent from the primary series, vetoes an IPO exemption.
    if any(b['t'] <= end for row in snapshot_rows(db, code) for b in json.loads(row['payload'])):
        return False
    for status, raw in db.execute('SELECT status,detail FROM checks WHERE code=? AND start<=?', (code,end)):
        proof = json.loads(raw)
        if (status == 'complete' or proof.get('present') or proof.get('suspended')
                or proof.get('conflict_dates') or proof.get('invalid_dates')
                or (proof.get('listing_date') or '9999-12-31') <= end):
            return False
    return True


async def _traded(code, start, end):
    async with engine.connect() as db:
        return (await db.execute(text("""
            SELECT EXISTS(SELECT 1 FROM wb_market_minute
                WHERE code=:code AND trade_date BETWEEN :start AND :end AND price>0)
            OR EXISTS(SELECT 1 FROM wb_market_minute_calibration
                WHERE code=:code AND trade_date BETWEEN :start AND :end AND price>0)
        """), dict(code=code,start=date.fromisoformat(start),end=date.fromisoformat(end)))).scalar_one()


async def verify_failed_ipo(full_code, start, end, sessions, failed_api, lookup):
    """Classify one terminal daily 500 using independent, dated issuance receipts.

    Never write a bar, extend a receipt into an earlier PIT snapshot, or treat an
    unverified symbol as suspended. The normal error path owns all other cases.
    """
    from app.chart_feed.listing_dates import listed_at
    code, market = full_code.split('.')
    if (not sessions or end not in sessions or (listed_at(code) or '9999-12-31') <= end
            or failed_api not in ('kline_vip_history','kline_history','market_bj_kline')):
        return None
    def check_or_record(proof=None):
        with closing(connect()) as db, db:
            if proof is not None:
                db.execute('BEGIN IMMEDIATE')
            if not _no_daily_history(db, code, end):
                return False
            if proof is not None:
                detail = {k:v for k,v in proof.items() if k!='items'}
                db.execute('INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?)',
                           (start,end,code,'not_applicable',json.dumps(detail),datetime.now(SH).isoformat()))
            return True

    async def receipt(api, params, field):
        reply = await lookup(api, params)
        meta = reply.get('_meta') or {}
        stamp = quote_time(meta.get('fetchedAt'))
        if (not reply.get('ok') or meta.get('stale') or not stamp
                or stamp > datetime.now(SH) or meta.get('api',api) != api):
            return None, None
        data = reply.get('data')
        rows = [data] if isinstance(data,dict) and field in data else records(data)
        matches = [r for r in rows if str(r.get(field,'')).zfill(6)==code]
        return (matches[0] if len(matches)==1 else None), stamp

    try:
        if not await asyncio.to_thread(check_or_record):
            return None
        stock, instrument_at = await receipt('basic_stock_instrument',{'full_code':full_code},'ii')
        if not stock or stock.get('od')!='新股' or stock.get('ei')!=market:
            return None
        ipo, calendar_at = await receipt('basic_ipo_calendar',{},'zqdm')
        if (not ipo or ipo.get('ssrq') not in (None,'','-')
                or any(number(ipo.get(k)) not in (None,0) for k in ('zxj','srspj'))):
            return None
        result = apply_ipo_calendar(inspect([],sessions,start,end),ipo,end,True)
        if not result.get('listing_pending'):
            return None
        subscribed = result['listing_check']['subscription_date']
        if (subscribed > end or subscribed > min(instrument_at,calendar_at).date().isoformat()
                or await asyncio.wait_for(_traded(code,start,end),timeout=5)):
            return None
        result['listing_check'].update(full_code=full_code, instrument_api='basic_stock_instrument',
                                      instrument_at=instrument_at.isoformat(),calendar_at=calendar_at.isoformat())
        result['gateway_error'] = {'api':failed_api,'code':'500'}
        if await asyncio.to_thread(check_or_record,result):
            return result
    except (OSError, TimeoutError, SQLAlchemyError, sqlite3.Error, ValueError, KeyError, TypeError):
        # Metadata failures never turn an unverified 500 into a successful day.
        return None
    return None


def write_snapshot(connection, code, items, endpoint, fetched_at):
 if not items:
  return
 if not connection.in_transaction:
  connection.execute('BEGIN IMMEDIATE')
 dates={b['t'] for b in items}
 windows=[(row,{b['t'] for b in json.loads(row['payload'])}) for row in snapshot_rows(connection,code)]
 if any(dates<stored for _,stored in windows):
  return
 primary=next((stored for row,stored in windows if row['id'] is None),set())
 payload=json.dumps(items,ensure_ascii=False)
 # A shift in the window or a gap inside it must not displace dates we already have.
 if primary<=dates:
  connection.execute('INSERT OR REPLACE INTO series VALUES(?,?,?,?,?)',
                     (code,'f',fetched_at,endpoint,payload))
 else:
  connection.execute('INSERT INTO series_windows(code,fetched_at,endpoint,payload) VALUES(?,?,?,?)',
                     (code,fetched_at,endpoint,payload))
 redundant=[(row['id'],) for row,stored in windows if row['id'] is not None and stored<=dates]
 connection.executemany('DELETE FROM series_windows WHERE id=?',redundant)


def persist(code,start,end,result,payload=None,endpoint=None,fetched_at=None):
 now=datetime.now(SH).isoformat();detail={k:v for k,v in result.items() if k!='items'}
 # The count stays for reports; dated proof lets later readers certify exactly
 # which sessions this verification covered (local_daily._confirmed_prefix).
 if isinstance(detail.get('present'),int):
  detail['present_dates']=sorted(b['t'] for b in result.get('items',[]) if start<=b['t']<=end)
 with connect() as c:
  if payload and result.get('items') and not result.get('conflict_dates') and not result.get('invalid_dates'):
   write_snapshot(c,code,result['items'],endpoint,fetched_at or now)
  c.execute('INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?)',(start,end,code,result['status'],json.dumps(detail,ensure_ascii=False),now))

def read_series(code,day):
 path=ROOT/'daily_unified.sqlite3'
 if not path.exists():return None
 with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10) as c:
  c.row_factory=sqlite3.Row
  rows=snapshot_rows(c,code)
  meta=c.execute('SELECT detail FROM checks WHERE code=? ORDER BY checked_at DESC LIMIT 1',(code,)).fetchone()
 versions=[]
 for row in rows:
  items=[b for b in json.loads(row['payload']) if b['t']<day]
  if items:
   versions.append((row,items))
 if not versions:return None
 row,bars=max(versions,key=lambda revision:(revision[1][-1]['t'],len(revision[1]),revision[0]['fetched_at'] or ''))
 return {'key':'unified','items':bars,'adjustment':'前复权','status':'ready','end':bars[-1]['t'],'count':len(bars),'fetched_at':row['fetched_at'],'listing_date':json.loads(meta['detail']).get('listing_date') if meta else None}


def snapshot_length(code,end,sessions):
 path=ROOT/'daily_unified.sqlite3'
 if not path.exists():return 500
 with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10) as c:
  c.row_factory=sqlite3.Row
  stored={b['t'] for row in snapshot_rows(c,code) for b in json.loads(row['payload']) if b['t']<=end}
 if not stored:return 500
 start=min(stored)
 return max(500,len(stored | {day for day in sessions if start<=day<=end}))


async def refresh_chart_snapshot(code,end,sessions):
 """Store a whole, checked daily series for the chart, independently of frozen signals."""
 api='market_bj_kline' if code.startswith(('4','8','92')) else 'kline_history'
 full_code=code+'.BJ' if api=='market_bj_kline' else code
 limit=await asyncio.to_thread(snapshot_length,code,end,sessions)
 response=await liangmai.call(api,dict(full_code=full_code,interval='d',cq='f',
                                       et=end.replace('-',''),lt=limit),ttl=300)
 if not response.get('ok'):
  return None
 checked=inspect(response.get('data'),sessions,min(sessions),end)
 if not checked['items'] or checked['conflict_dates'] or checked['invalid_dates']:
  return None
 def store():
  with connect() as connection:
   write_snapshot(connection,code,checked['items'],api,response.get('_meta',{}).get('fetchedAt') or datetime.now(SH).isoformat())
  return read_series(code,(date.fromisoformat(end)+timedelta(days=1)).isoformat())
 return await asyncio.to_thread(store)

def status(start,end):
 with connect() as c:rs=[dict(r) for r in c.execute('SELECT code,status,detail,checked_at FROM checks WHERE start=? AND end=? ORDER BY code',(start,end))]
 counts={}
 for r in rs:counts[r['status']]=counts.get(r['status'],0)+1;r['detail']=json.loads(r['detail'])
 return {'start':start,'end':end,'checked':len(rs),'counts':counts,'items':rs}

def reuse_cached(code,start,end,sessions,offering=None):
 """Revalidate an existing snapshot for a wider range without any vendor call."""
 with connect() as c:
  row=c.execute('SELECT payload FROM series WHERE code=?',(code,)).fetchone()
  previous=[json.loads(r['detail']) for r in c.execute('SELECT detail FROM checks WHERE code=? ORDER BY checked_at DESC',(code,))]
  may_reuse_ipo=any(r.get('listing_pending') for r in previous) and _no_daily_history(c,code,end)
 bars=json.loads(row['payload']) if row else []
 result=inspect(bars,sessions,start,end)
 for prior in previous:
  if prior.get('listing_date'):
   result=apply_listing(result,prior['listing_date'])
  proof=prior.get('listing_check',{})
  if may_reuse_ipo and prior.get('listing_pending') and proof.get('instrument_status')=='新股':
   result=apply_ipo_calendar(result,{'sgrq':proof.get('subscription_date'),'zqjkrq':proof.get('payment_date')},end,True)
   if result.get('listing_pending'):
    result['listing_check']=proof
    if prior.get('gateway_error'):result['gateway_error']=prior['gateway_error']
    break
 if offering and result['missing']:
  result=apply_ipo_calendar(result,offering,end)
  if result.get('listing_date'):
   result['listing_check']={'api':'basic_ipo_calendar','code':code,'listing_date':result['listing_date']}
 # Leave unresolved symbols unattempted so the normal collector will fetch them.
 if result['status'] in ('complete','not_applicable'):
  result['reused_snapshot']=True
  persist(code,start,end,result)
  return True
 return False

async def universe(start,end):
 today=datetime.now(SH).date().isoformat()
 for d in (start,end):date.fromisoformat(d)
 if start>end or end>=today:raise ValueError('只补截至上一交易日的完整日线')
 sessions=await stored_calendar()
 expected=[d for d in sessions if start<=d<=end]
 if not expected or end not in expected:raise ValueError('目标结束日期必须为已核验交易日')
 async with engine.connect() as db:
  row=(await db.execute(text("SELECT status,payload FROM wb_evidence WHERE api='basic_stock_list' AND trade_date=:day"),{'day':today})).mappings().first()
 item=dict(row) if row else {}
 if item.get('status')!='ready':
  r=await liangmai.call('basic_stock_list',{},ttl=86400)
  await wb.save_evidence('basic_stock_list',today,r);item=(await wb.evidence(today)).get('basic_stock_list',{})
 stocks=[]
 for r in records(item.get('payload')):
  full=str(r.get('dm') or '').upper();code=full.split('.')[0]
  if re.fullmatch(r'\d{6}',code) and code.startswith(('00','30','60','68','43','83','87','88','92')):
   market=(r.get('jys') or full.split('.')[-1]).upper()
   if market in ('SH','SZ','BJ'):stocks.append({'code':code,'full_code':code+'.'+market,'name':r.get('mc')})
 if not stocks:raise ValueError('股票目录未就绪')
 return {'start':start,'end':end,'sessions':expected,'stocks':list({r['code']:r for r in stocks}.values()),'scope':'量脉当前沪深京股票目录；不宣称已覆盖期间退市且从目录移除的股票'}

async def collect_batch(start,end,codes,retry=False):
 async with BATCH_LOCK:
  meta=await universe(start,end);members={r['code']:r for r in meta['stocks']}
  if any(c not in members for c in codes):raise ValueError('代码不在当前沪深京股票目录')
  checked=await asyncio.to_thread(status,start,end);done={r['code']:r['status'] for r in checked['items'] if r['status'] in ('complete','not_applicable')}
  async def one(code):
   if code in done and not retry:return {'code':code,'status':done[code],'skipped':True}
   async with SEMAPHORE:
    params={'full_code':members[code]['full_code'],'interval':'d','cq':'f','et':end.replace('-',''),'lt':500}
    api='market_bj_kline' if params['full_code'].endswith('.BJ') else 'kline_vip_history' if retry else 'kline_history'
    # A batch backfill queues behind the shared wire slots and token bucket;
    # the default 25s budget turned that queueing into deadline_exceeded for
    # most symbols (2026-12-11: 88/120 errors while the upstream answered in
    # 0.6s). Give the collector room for the queue plus one 60s HTTP attempt.
    response=await liangmai.call(api,params,ttl=3600,timeout=60)
    if (api=='kline_vip_history' and not response.get('ok') and not response.get('_meta',{}).get('retryAfterSeconds')
        and str(response.get('code')) not in {'401','403','429','60036','unauthorized','forbidden','token_missing','rate_limited'}):
     api='kline_history'
     response=await liangmai.call(api,params,ttl=3600,timeout=60)
    if not response.get('ok'):
     result={'status':'error','error_code':str(response.get('code')),'retry_after':response.get('_meta',{}).get('retryAfterSeconds'),'missing':meta['sessions']}
     if retry and result['error_code']=='500' and not result['retry_after']:
      async def lookup(name, query):
       return await liangmai.call(name,query,ttl=86400)
      proof=await verify_failed_ipo(params['full_code'],start,end,meta['sessions'],api,lookup)
      if proof:
       return {'code':code,**{k:v for k,v in proof.items() if k!='items'}}
     if code not in done:
      await asyncio.to_thread(persist,code,start,end,result)
     return {'code':code,**result}
    result=inspect(response.get('data'),meta['sessions'],start,end)
    if retry and result['missing']:
     listing=await liangmai.call('basic_stock_instrument',{'full_code':members[code]['full_code']},ttl=86400)
     body=listing.get('data')
     entries=[body] if isinstance(body,dict) and 'ii' in body else records(body)
     item=next((r for r in entries if str(r.get('ii','')).zfill(6)==code and str(r.get('ei','')).upper()==params['full_code'].split('.')[-1]),None)
     if listing.get('ok') and item:
      result=apply_listing(result,item.get('od'))
      result['listing_check']={'api':'basic_stock_instrument','raw_date':str(item.get('od','')),'fetched_at':listing.get('_meta',{}).get('fetchedAt')}
     if result['missing']:
      ipo=await liangmai.call('basic_ipo_calendar',{},ttl=86400)
      offering=next((r for r in records(ipo.get('data')) if str(r.get('zqdm','')).zfill(6)==code),None)
      if ipo.get('ok') and offering:
       result=apply_ipo_calendar(result,offering,end,instrument_new=bool(listing.get('ok') and item and str(item.get('od','')).strip()=='新股'))
       if result.get('listing_date'):result['listing_check']={'api':'basic_ipo_calendar','code':code,'listing_date':result['listing_date']}
    await asyncio.to_thread(persist,code,start,end,result,response.get('data'),api,response.get('_meta',{}).get('fetchedAt'))
    return {'code':code,**{k:v for k,v in result.items() if k!='items'}}
  return {'items':await asyncio.gather(*(one(c) for c in dict.fromkeys(codes)))}
