"""One searchable index over preserved historical stores; source bars stay read-only."""
import json,os,sqlite3
from pathlib import Path
from datetime import datetime
from app.services.daily_warehouse import ROOT

INDEX=ROOT/'history_index.sqlite3'
def build(paths):
 INDEX.parent.mkdir(parents=True,exist_ok=True)
 tmp=INDEX.with_suffix('.building.sqlite3')
 if tmp.exists():tmp.unlink()
 with sqlite3.connect(tmp) as out:
  out.executescript('''CREATE TABLE datasets(id INTEGER PRIMARY KEY,path TEXT UNIQUE,size INTEGER,mtime_ns INTEGER,rows INTEGER,start TEXT,end TEXT);
   CREATE TABLE coverage(dataset_id INTEGER,code TEXT,original_code TEXT,rows INTEGER,start TEXT,end TEXT);
   CREATE INDEX coverage_code ON coverage(code,dataset_id);
   CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);''')
  for path in dict.fromkeys(map(str,paths)):
   p=Path(path).resolve();before=p.stat()
   with sqlite3.connect(p.as_uri()+'?mode=ro',uri=True,timeout=10) as src:
    src.execute('PRAGMA query_only=ON');src.execute('BEGIN')
    rows=src.execute('SELECT code,count(*),min(trade_date),max(trade_date) FROM stock_daily_kline GROUP BY code').fetchall()
   after=p.stat()
   if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise ValueError('历史库在建立索引时改变，请稍后重试')
   total=sum(r[1] for r in rows);start=min((r[2] for r in rows),default=None);end=max((r[3] for r in rows),default=None)
   sid=out.execute('INSERT INTO datasets(path,size,mtime_ns,rows,start,end) VALUES(?,?,?,?,?,?)',(str(p),after.st_size,after.st_mtime_ns,total,start,end)).lastrowid
   out.executemany('INSERT INTO coverage VALUES(?,?,?,?,?,?)',[(sid,str(r[0]).split('.')[0],*r) for r in rows])
   print(json.dumps({'indexed':p.name,'records':total,'start':start,'end':end},ensure_ascii=False),flush=True)
  out.execute('INSERT INTO metadata VALUES(?,?)',('built_at',datetime.now().astimezone().isoformat()))
  assert out.execute('PRAGMA quick_check').fetchone()[0]=='ok'
 tmp.chmod(0o600);os.replace(tmp,INDEX)
 return summary()

def summary():
 if not INDEX.exists():return {'status':'unindexed'}
 with sqlite3.connect(INDEX.resolve().as_uri()+'?mode=ro',uri=True) as c:
  c.row_factory=sqlite3.Row
  sources=[dict(r) for r in c.execute('SELECT * FROM datasets')]
  row=c.execute('SELECT sum(rows),min(start),max(end) FROM datasets').fetchone()
  codes=c.execute('SELECT count(distinct code) FROM coverage').fetchone()[0]
  built=c.execute("SELECT value FROM metadata WHERE key='built_at'").fetchone()[0]
 stale=[]
 for r in sources:
  try:
   st=Path(r['path']).stat()
   if (st.st_size,st.st_mtime_ns)!=(r['size'],r['mtime_ns']):stale.append(r['id'])
  except OSError:stale.append(r['id'])
 return {'status':'stale' if stale else 'ready','datasets':len(sources),'records':row[0] or 0,'start':row[1],'end':row[2],
         'codes':codes,'built_at':built,'stale_datasets':stale,'note':'历史库存量统计含不同来源重复记录，日期范围不等于逐日完整；复权口径需分来源核验。'}

def candidate_paths(code,configured):
 """Skip known-empty stores only when their index fingerprint is still current."""
 if not INDEX.exists():return configured
 try:
  with sqlite3.connect(INDEX.resolve().as_uri()+'?mode=ro',uri=True) as c:
   indexed={r[0]:(r[1],r[2],r[3]) for r in c.execute('SELECT path,size,mtime_ns,id FROM datasets')}
   present={r[0] for r in c.execute('SELECT DISTINCT dataset_id FROM coverage WHERE code=?',(code,))}
  result=[]
  for path in configured:
   p=Path(path).resolve();known=indexed.get(str(p))
   if known:
    st=p.stat()
    if (st.st_size,st.st_mtime_ns)==known[:2] and known[2] not in present:continue
   result.append(path)
  return result
 except (sqlite3.Error,OSError):return configured

def coverage(code,start,end,sessions,paths):
 from app.services import daily_warehouse as dw
 from app.services.legacy_history import read_daily
 from datetime import date,timedelta
 expected={d for d in sessions if start<=d<=end}
 current=dw.read_series(code,(date.fromisoformat(end)+timedelta(days=1)).isoformat())
 verified={b['t'] for b in (current or {}).get('items',[]) if start<=b['t']<=end}
 archived=set();unreadable=0
 full=code+('.SH' if code.startswith('6') else '.BJ' if code.startswith(('4','8','9')) else '.SZ')
 for path in candidate_paths(code,paths):
  packet=read_daily(path,full,end,limit=100000,start=start)
  if not packet.get('items'):packet=read_daily(path,code,end,limit=100000,start=start)
  if not packet.get('ok'):unreadable+=1
  archived.update(r['trade_date'] for r in packet.get('items',[]))
 pre={d for d in expected if current and current.get('listing_date') and d<current['listing_date']}
 suspended=set()
 path=dw.ROOT/'daily_unified.sqlite3'
 if path.exists():
  with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as c:
   for row in c.execute('SELECT detail FROM checks WHERE code=?',(code,)):
    detail=json.loads(row[0]);pre.update(expected&set(detail.get('pre_listing',[])));suspended.update(expected&set(detail.get('suspended',[])))
 missing=sorted(expected-verified-archived-pre-suspended)
 return {'code':code,'start':start,'end':end,'expected':len(expected-pre),'verified_days':len((expected-pre)&verified),
         'archive_only_days':len((expected-pre)&(archived-verified)),'pre_listing_days':len(pre),'suspended_days':len(suspended-verified-archived-pre),
         'missing':missing,'unreadable_sources':unreadable,'gap_status':'uncertain' if unreadable else 'checked',
         'note':'旧库有价格记录仍需核验复权，不能直接作为实盘信号；库不可读时不能断定本地缺失。'}
