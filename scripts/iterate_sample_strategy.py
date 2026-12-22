"""Deterministic, chronological daily-bar research. Never activates execution rules."""
import argparse,hashlib,json,sqlite3,sys,math
from pathlib import Path
from collections import Counter,defaultdict
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.services.strategy_evidence import metrics
VERSION='close-volume-sample-v1'
POLICIES=[dict(id=f'{shape}_h{h}',shape=shape,hold=h,target=None,stop=None) for shape in ('breakout','pullback') for h in (1,3,5)]+[dict(id='breakout_h3_tp5_sl3',shape='breakout',hold=3,target=.05,stop=.03)]
SPLITS=[('train','2026-01-01','2026-06-30'),('validation','2026-07-01','2026-08-31'),('test','2026-09-01','2026-09-21')]
def finite(v):return isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)
def good(b):return b and all(finite(b.get(k)) and b[k]>0 for k in ('o','h','l','c')) and b['l']<=min(b['o'],b['c'])<=max(b['o'],b['c'])<=b['h']
def signal(history):
 if len(history)!=65 or not all(good(b) for b in history):return None
 close=[b['c'] for b in history];ma20=sum(close[-20:])/20;ma60=sum(close[-60:])/60
 amounts=[b.get('a') for b in history[-20:]]
 if not all(finite(v) and v>=0 for v in amounts):return None
 avg=sum(amounts)/20;last=history[-1];bias=last['c']/ma20-1
 if not(ma20>ma60 and ma20>sum(close[-25:-5])/20 and 0<=bias<=.08 and avg>=1e8):return None
 breakout=last['c']>max(b['h'] for b in history[-21:-1]) and last['a']>=avg*1.2
 pullback=last['l']<=ma20*1.015 and last['c']>last['o'] and bias<=.03
 return {'breakout':breakout,'pullback':pullback,'rank':last['c']/close[-21]-1,'amount20':avg}
def outcome(bars,signal_day,future,p,segment_end,code):
 needed=future[:p['hold']+1]
 if len(needed)!=p['hold']+1 or needed[-1]>segment_end:return {'status':'purged_boundary'}
 rows=[bars.get(d) for d in needed]
 if not all(good(b) for b in rows):return {'status':'missing'}
 entry=rows[0]['o'];previous=bars[signal_day]['c'];gap=entry/previous-1
 if not -.02<=gap<=.04 or rows[0]['h']==rows[0]['l']:return {'status':'entry_filtered'}
 price=None;exit_day=None;ambiguous=False
 for i,b in enumerate(rows[1:],1):
  limit=.195 if code.startswith(('300','301')) else .095
  if b['h']==b['l'] or b['c']/rows[i-1]['c']-1<=-limit:return {'status':'blocked_proxy'}
  if p['target'] is not None:
   target=entry*(1+p['target']);stop=entry*(1-p['stop'])
   if b['o']<=stop:price=b['o']
   elif b['o']>=target:price=target
   elif b['l']<=stop:price=stop;ambiguous=b['h']>=target
   elif b['h']>=target:price=target
  if price is not None:exit_day=needed[i];break
 if price is None:price=rows[-1]['c'];exit_day=needed[-1]
 return {'status':'reference','net_pct':round((price/entry-1)*100-.4,4),'entry_day':needed[0],'exit_day':exit_day,'ambiguous':ambiguous}
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--calendar',type=Path,required=True);ap.add_argument('--per-group',type=int,default=100);args=ap.parse_args()
 raw=json.loads(args.calendar.read_text());raw=[v for a in raw for v in a] if raw and isinstance(raw[0],list) else raw
 days=sorted({str(d)[:10] if '-' in str(d) else str(d)[:4]+'-'+str(d)[4:6]+'-'+str(d)[6:8] for d in raw})
 path=Path.home()/'.local/share/guanmai/warehouse/daily_unified.sqlite3'
 con=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
 groups=defaultdict(list)
 for (code,) in con.execute("SELECT code FROM series WHERE adjustment='f'"):
  group='growth' if code.startswith(('300','301')) else 'sme' if code.startswith(('002','003')) else 'sh' if code.startswith('60') else 'sz' if code.startswith(('000','001')) else None
  if group:groups[group].append(code)
 chosen=[c for g in sorted(groups) for c in sorted(groups[g],key=lambda c:hashlib.sha256((VERSION+c).encode()).hexdigest())[:args.per_group]]
 candidates=defaultdict(list);digest=hashlib.sha256();missing=0
 for code in chosen:
  payload=con.execute('SELECT payload FROM series WHERE code=?',(code,)).fetchone()[0];digest.update(code.encode()+payload.encode());bars={b['t']:b for b in json.loads(payload)}
  for j,day in enumerate(days):
   if not '2026-01-01'<=day<='2026-09-21':continue
   expected=days[max(0,j-64):j+1]
   if len(expected)!=65 or any(d not in bars for d in expected):missing+=1;continue
   feature=signal([bars[d] for d in expected])
   if feature:
    for shape in ('breakout','pullback'):
     if feature[shape]:candidates[(day,shape)].append((feature['rank'],code,bars))
 rows=[];trades=[]
 for split,start,end in SPLITS:
  for p in POLICIES:
   outcomes=[]
   for j,day in enumerate(days):
    if not start<=day<=end:continue
    # Rank and cap before examining next day's gap or any exit data. Never backfill rejected picks.
    for rank,code,bars in sorted(candidates.get((day,p['shape']),[]),key=lambda x:(-x[0],x[1]))[:5]:
     result=outcome(bars,day,days[j+1:],p,end,code);outcomes.append(result)
     trades.append(dict(split=split,policy=p['id'],signal_day=day,code=code,**result))
   valid=[r for r in outcomes if r['status']=='reference'];m=metrics([r['net_pct'] for r in valid])
   rows.append(dict(split=split,policy=p['id'],**m,signal_count=len(outcomes),entry_days=len({r['entry_day'] for r in valid}),statuses=dict(Counter(r['status'] for r in outcomes)),ambiguous=sum(r.get('ambiguous',False) for r in valid)))
 eligible=[r for r in rows if r['split']=='train' and r['count']>=100 and r['entry_days']>=20 and (r['mean_net_pct'] or 0)>0 and (r['profit_factor'] or 0)>=1.2 and not any(r['statuses'].get(k,0) for k in ('missing','blocked_proxy'))]
 selected=max(eligible,key=lambda r:r['mean_net_pct'])['policy'] if eligible else None
 report=dict(version=VERSION,generated_at=datetime.now().astimezone().isoformat(),policies=POLICIES,splits=SPLITS,sample_count=len(chosen),codes=chosen,source_sha256=digest.hexdigest(),calendar_sha256=hashlib.sha256(args.calendar.read_bytes()).hexdigest(),missing_signal_windows=missing,rows=rows,trades=trades,selected_from_training=selected,automatic_activation=False,
 rules='盘后65日结构：MA20>MA60且抬升，乖离0—8%，20日均额≥1亿；突破前20日高点且金额≥均额1.2倍，或回踩MA20附近收阳。按20日动量每日最多5只；次日开盘跳空-2%至4%才参考入场，不补位。最早入场后下一交易日退出。',
 limitations=['前复权日线参考路径；未核验分钟/逐笔成交、历史ST/退市范围、真实涨跌停和整手约束。','固定往返成本0.4个百分点为敏感性假设，不是实际账单；无组合资金曲线，重叠持仓不代表账户收益。','按当前保存股票范围分层确定400只样本，存在存续偏差；历史日线使用当前复权快照。','固定日期隔离，跨分段退出被剔除；独立持有期样本可能不同。9月只作本轮留出，下一轮不能反复调参后仍称未见样本。','日线止盈止损同根先后不明时止损优先；阻塞/缺失保留状态，不算零收益。样本高胜率不触发自动交易。'])
 report['script_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
 report['decision']='未通过：只保留研究，不替换实时策略'
 if selected:
  check=[r for r in rows if r['policy']==selected and r['split'] in ('validation','test')]
  if all(r['count']>=30 and r['entry_days']>=20 and (r['mean_net_pct'] or 0)>0 and (r['profit_factor'] or 0)>=1.2 and not any(r['statuses'].get(k,0) for k in ('missing','blocked_proxy')) for r in check):report['decision']='达到研究门槛，仍需独立前瞻纸面验证'
 out=ROOT/'data/research/sample_iteration.json'
 archive=out.parent/'sample_runs';archive.mkdir(exist_ok=True)
 frozen=archive/(datetime.now().strftime('%Y%m%dT%H%M%S%f')+'-'+VERSION+'.json')
 encoded=json.dumps(report,ensure_ascii=False,indent=2)
 with frozen.open('x') as f:f.write(encoded)
 out.with_suffix('.tmp').write_text(encoded);out.with_suffix('.tmp').replace(out)
 print(json.dumps({k:v for k,v in report.items() if k not in ('trades','codes')},ensure_ascii=False,indent=2))
if __name__=='__main__':main()
