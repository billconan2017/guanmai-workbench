"""Bounded, read-only monthly reconstruction; never changes live strategy thresholds."""
import argparse,json,sqlite3,sys,hashlib
from pathlib import Path
from collections import Counter,defaultdict
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.services.archive_minutes import ArchiveMinutes
from app.services.legacy_replay import feature,price_paths
from app.services.legacy_rules.stage import _intraday_stage_status

SEGMENTS=[('2026-05','2026-05-13','2026-05-31'),('2026-06','2026-06-01','2026-06-30'),('2026-07','2026-07-01','2026-07-20')]
def connect(p):
 c=sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row;c.execute('PRAGMA query_only=ON');return c

def main():
 ap=argparse.ArgumentParser();ap.add_argument('--warehouse',type=Path,required=True);ap.add_argument('--archive',type=Path,required=True);ap.add_argument('--parquet',type=Path,required=True);args=ap.parse_args()
 dbs=[connect(args.warehouse/n) for n in ('market_cache.db','market_cache_backup.db','market_cache_cold.db')]
 key=hashlib.sha256(json.dumps(['basic_trade_calendar',{'year':'2026'}],sort_keys=True).encode()).hexdigest()
 cal=json.loads((ROOT/'data/research/recent_evidence'/f'{key}.json').read_text())['data']
 sessions=sorted({d[:4]+'-'+d[4:6]+'-'+d[6:8] if len(d)==8 else d[:10] for d in cal if isinstance(d,str) and len(d)>=8})
 if not sessions:raise ValueError('Verified calendar missing')
 adapter=ArchiveMinutes(args.archive,args.parquet)
 report={'complete':False,'generated_at':datetime.now().astimezone().isoformat(),'segments':[],'trades':[],
  'note':'固定月份分段重建旧承接/修复规则；种子可能事后回填，非当前v2策略实盘业绩。均价由成交额/已校验单位的累计成交量推算，旧avg=close已弃用。每笔前日到T+5使用同一日线库，并核对入场日价格范围；复权口径仍未完整核验。表中仅为下一分钟收盘参考价到T+1/3/5的价格路径，不含手续费、停牌/涨跌停成交约束，不能视为可实现收益或盈利保证。月份预先固定，无调参或样本外有效性宣称。'}
 out=ROOT/'data/research/archive_segments.json';out.parent.mkdir(parents=True,exist_ok=True)
 def save():
  tmp=out.with_suffix('.tmp');tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2));tmp.replace(out)
 for label,start,end in SEGMENTS:
  seeds={}
  for r in dbs[0].execute("SELECT trade_date,stock_code,stock_name,jjzf,created_at FROM intraday_selection_result WHERE stage='observe925' AND trade_date BETWEEN ? AND ? ORDER BY trade_date,rank_no",(start,end)):
   r=dict(r);seeds.setdefault((r['trade_date'],r['stock_code']),r)
  days=defaultdict(list)
  for (day,code),r in seeds.items():days[day].append(r)
  counts=Counter();excluded=Counter();rules=Counter()
  seg={'segment':label,'start':start,'end':end,'seed_count':len(seeds),'days':len(days),'complete':False,'coverage':{},'excluded':{},'comparisons':[]};report['segments'].append(seg)
  for day,rows in sorted(days.items()):
   try:packets=adapter.day(day,[r['stock_code'] for r in rows])
   except Exception as exc:
    excluded['档案读取失败:'+type(exc).__name__]+=len(rows);continue
   for r in rows:
    code=r['stock_code'];full=code+('.SH' if code.startswith('6') else '.SZ');packet=packets[code]
    baseline=any(db.execute("SELECT 1 FROM stock_minute_kline WHERE code IN (?,?) AND trade_date=? AND period=1 AND time>='09:30' AND time<'10:00' LIMIT 1",(code,full,day)).fetchone() for db in dbs[:2])
    counts['sqlite_minute_seeds']+=int(baseline)
    if packet['status']!='ready':excluded['档案'+packet['status']]+=1;continue
    if packet.get('invalid_rows'):excluded['档案存在异常行']+=1;continue
    counts['archive_minute_seeds']+=1;counts['new_minute_seeds']+=int(not baseline);counts['crosschecked_seeds']+=int(packet['crosscheck']=='matched')
    minute=packet['items']
    ix=sessions.index(day) if day in sessions else -1
    if ix<=0 or ix+5>=len(sessions):excluded['交易日历不足']+=1;continue
    needed=sessions[ix-1:ix+6];daily={};daily_source=None
    for n,db in enumerate(dbs):
     series={b['trade_date']:dict(b) for b in db.execute('SELECT * FROM stock_daily_kline WHERE code IN (?,?) AND trade_date BETWEEN ? AND ?',(code,full,needed[0],needed[-1]))}
     if all(d in series for d in needed):daily=series;daily_source=n;break
    if not daily:excluded['单一来源前日到T+5日线不完整']+=1;continue
    prev=daily[needed[0]];current=daily[day]
    if not prev.get('close') or prev['close']<=0:excluded['昨收无效']+=1;continue
    if not current.get('low') or not current.get('high') or any(b['low']<current['low']-.02 or b['high']>current['high']+.02 for b in minute):excluded['分钟与日线价格范围冲突']+=1;continue
    if r['jjzf'] is None:excluded['竞价涨幅缺失']+=1;continue
    counts['coherent_daily_seeds']+=1
    feats={t:feature(minute,t,prev['close']) for t in ('09:31','09:40')}
    inp={'code':code,'date':day,'jjzf':r['jjzf']}
    for stage,until,target,next_time in [('945','09:31','早确认池','09:32'),('1000','09:40','加仓确认池','09:41')]:
     if feats[until] is None:excluded[until+'连续分钟或均价不足']+=1;continue
     status,_,_,_=_intraday_stage_status(inp,prev,stage,lambda code,date,until,prev_close=None:feats[until]);rules[until+' '+status]+=1
     if status!=target:continue
     entry=next((b['price'] for b in minute if b['time']==next_time),None)
     paths=price_paths(entry,daily,sessions[ix+1:ix+6]) if entry else None
     if not paths:excluded['通过但后续路径无效']+=1;continue
     report['trades'].append({'segment':label,'day':day,'code':code,'name':r['stock_name'],'stage':until,'entry_time':next_time,'entry_price':entry,'paths':paths,'minute_source':packet['source'],'daily_source_index':daily_source,'seed_created_at':r['created_at'],'record_was_backfilled':not str(r['created_at']).startswith(day)})
   seg.update(coverage=dict(counts),excluded=dict(excluded),rule_counts=dict(rules),last_day=day);save()
   print(json.dumps({'segment':label,'processed_day':day,'coverage':dict(counts)},ensure_ascii=False),flush=True)
  for stage in ('09:31','09:40'):
   cohort=[t for t in report['trades'] if t['segment']==label and t['stage']==stage]
   for h in (1,3,5):
    vals=[p['price_change_pct'] for t in cohort for p in t['paths'] if p['hold']==h]
    seg['comparisons'].append({'stage':stage,'hold':h,'count':len(vals),'positive_rate':round(sum(v>0 for v in vals)/len(vals)*100,2) if vals else None,'mean_price_change':round(sum(vals)/len(vals),3) if vals else None})
  seg.update(complete=True,coverage=dict(counts),excluded=dict(excluded),rule_counts=dict(rules));save()
 report['complete']=True;report['rule_sha256']=hashlib.sha256((ROOT/'backend/app/services/legacy_rules/stage.py').read_bytes()).hexdigest();save()
 for db in dbs:db.close()
 print('Completed '+str(out))
if __name__=='__main__':main()
