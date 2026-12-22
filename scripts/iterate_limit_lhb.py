"""Read-only limit-up + Dragon/Tiger research, separated from live execution."""
import json,sqlite3,hashlib,sys,re,argparse
from pathlib import Path
from collections import defaultdict,Counter
from datetime import datetime,date
sys.path.insert(0,str(Path(__file__).resolve().parent))
from iterate_sample_strategy import ROOT,outcome,metrics,good
VERSION='limit-lhb-ultrashort-v1'
SPLITS=[('train','2025-01-01','2025-12-31'),('validation','2026-01-01','2026-03-31'),('test','2026-04-01','2026-06-05')]
POLICIES=[dict(id=f'{shape}_h{hold}',shape=shape,hold=hold,target=None,stop=None,label=label+f' · 持有{hold}日') for shape,label in [('limit','涨停池对照'),('lhb','涨停＋龙虎榜净买入'),('lowboard','涨停＋龙虎榜＋首二板')] for hold in (1,2,3)]
def normalize(code):
 raw=str(code).split('.')[0]
 return raw if re.fullmatch(r'\d{6}',raw) else None
def positive_net(rows):
 # Listing reasons can repeat aggregate money; never sum across reasons or choose the best reason.
 if not rows or not all(isinstance(r,(int,float)) and not isinstance(r,bool) and __import__('math').isfinite(r) for r in rows):return None
 values=set(rows)
 return next(iter(values)) if len(values)==1 and next(iter(values))>0 and len(rows)==sum(r is not None for r in rows) else None
def main():
 global POLICIES,VERSION
 ap=argparse.ArgumentParser();ap.add_argument('--calendar',type=Path,default=ROOT/'data/research/trade_calendar_for_research.json');ap.add_argument('--extended-holds',action='store_true');args=ap.parse_args()
 if args.extended_holds:
  VERSION='limit-lhb-hold-study-v1'
  POLICIES=[dict(p,id=p['shape']+f'_h{h}',hold=h,label=p['label'].split(' · ')[0]+f' · 持有{h}日') for p in POLICIES if p['hold']==1 for h in (1,2,3,5,10)]
 warehouse=Path.home()/'.local/share/guanmai/warehouse';sources=[];pools={};lhb=defaultdict(list);coverage={};invalid=Counter()
 for filename in ('market_cache_cold.db','market_cache_backup.db'):
  path=warehouse/'legacy'/filename;c=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row
  sources.append({'file':filename,'size':path.stat().st_size,'mtime':path.stat().st_mtime_ns})
  for r in c.execute("SELECT * FROM stock_limit_history WHERE trade_date BETWEEN '2025-01-01' AND '2026-06-05' AND limit_type='ZT'"):
   code=normalize(r['code'])
   try:date.fromisoformat(r['trade_date'])
   except ValueError:invalid['invalid_date']+=1;continue
   if not code or not code.startswith(('00','60')) or any(x in str(r['name']).upper() for x in ('ST','退')):continue
   key=(r['trade_date'],code);pools[key]=dict(r)
  for r in c.execute("SELECT trade_date,code,lh_net_amt,total_amt FROM lhb_archive WHERE trade_date BETWEEN '2025-01-01' AND '2026-06-05'"):
   code=normalize(r['code'])
   try:date.fromisoformat(r['trade_date'])
   except ValueError:invalid['invalid_lhb_date']+=1;continue
   if code:lhb[(r['trade_date'],code)].append(r['lh_net_amt'])
  c.close()
 raw=json.loads(args.calendar.read_text());days=sorted({d[:4]+'-'+d[4:6]+'-'+d[6:8] if '-' not in d else d[:10] for a in raw for d in a});ix={d:i for i,d in enumerate(days)}
 pooldays={d for d,c in pools};lhbdays={d for d,c in lhb};eligible_days=pooldays&lhbdays
 coverage={'limit_dates':len(pooldays),'lhb_dates':len(lhbdays),'intersection_dates':len(eligible_days),'limit_rows':len(pools),'lhb_stock_days':len(lhb),'limit_start':min(pooldays),'limit_end':max(pooldays),'requested_start':'2025-01-01','available_end':'2026-06-05','seat_note':'本轮区间缺少足够席位明细，未计算机构/游资席位分','blogger_note':'历史观点更新时间不能证明发布时点，本轮不计分'}
 daily=sqlite3.connect((warehouse/'daily_unified.sqlite3').resolve().as_uri()+'?mode=ro',uri=True);cache={};digest=hashlib.sha256();candidates=defaultdict(list)
 for (day,code),r in sorted(pools.items()):
  if day not in eligible_days or day not in ix:continue
  if code not in cache:
   packet=daily.execute('SELECT payload FROM series WHERE code=? AND adjustment=?',(code,'f')).fetchone();cache[code]={b['t']:b for b in json.loads(packet[0])} if packet else {};digest.update(code.encode()+(packet[0].encode() if packet else b''))
  bars=cache[code];b=bars.get(day);amt=r.get('amount')
  if not good(b) or not isinstance(amt,(int,float)) or amt<1e8:invalid['price_or_amount_missing_or_low']+=1;continue
  if b['h']==b['l']:invalid['signal_one_price']+=1;continue
  net=positive_net(lhb.get((day,code),[]));ratio=net/amt if net else None
  board=r.get('board_count')
  base=dict(day=day,code=code,name=r['name'],amount=amt,net=net,ratio=ratio,board=board,bars=bars)
  candidates[(day,'limit')].append(base)
  if net:
   candidates[(day,'lhb')].append(base)
   if board in (1,2):candidates[(day,'lowboard')].append(base)
 rows=[];trades=[]
 for split,start,end in SPLITS:
  for p in POLICIES:
   selected=[]
   for d in days:
    if not start<=d<=end:continue
    rank=lambda r:(-(r['amount'] if p['shape']=='limit' else r['ratio']),-r['amount'],r['code'])
    for r in sorted(candidates.get((d,p['shape']),[]),key=rank)[:3]:
     result=outcome(r['bars'],d,days[ix[d]+1:],p,end,r['code'])
     t=dict(split=split,policy=p['id'],signal_day=d,code=r['code'],name=r['name'],lhb_net=r['net'],board=r['board'],**result);selected.append(t);trades.append(t)
   valid=[t for t in selected if t['status']=='reference'];rows.append(dict(split=split,policy=p['id'],**metrics([t['net_pct'] for t in valid]),signal_count=len(selected),entry_days=len({t['entry_day'] for t in valid}),statuses=dict(Counter(t['status'] for t in selected))))
 eligible=[r for r in rows if r['split']=='train' and r['policy'].startswith(('lhb_','lowboard_')) and r['count']>=100 and r['entry_days']>=20 and (r['mean_net_pct'] or 0)>0 and (r['profit_factor'] or 0)>=1.2 and not any(r['statuses'].get(k) for k in ('missing','blocked_proxy'))]
 chosen=max(eligible,key=lambda r:r['mean_net_pct'])['policy'] if eligible else None
 report=dict(version=VERSION,generated_at=datetime.now().astimezone().isoformat(),sample_count=len(cache),coverage=coverage,policies=POLICIES,splits=SPLITS,rows=rows,trades=trades,selected_from_training=chosen,automatic_activation=False,decision='研究未达升级门槛；不修改实盘/纸面执行',source_sha256=digest.hexdigest(),sources=sources,excluded=dict(invalid),
 rules='仅普通沪深主板实际涨停池：排除ST/退、单价K线，成交额≥1亿；龙虎榜重复原因不累加，净额冲突或缺失不通过。龙虎榜组按净买入/成交额排序，每日最多3只；首二板组要求已知连板数1或2。次日开盘跳空-2%至4%参考入场，T+1/2/3收盘参考退出。',
 limitations=['2025年用于训练，2026年1—3月验证、4月至6月5日留出；与之前纯量价样本重叠，本轮属新的探索实验，仍需未来前瞻验证。','来源是事后整理的历史涨停/龙虎榜档案，没有完整发布时刻；只用于次日研究，不冒充当时已收到的证据。','缺席位和可靠博主发布时间，不填零、不加虚构权重；龙虎榜未上榜不等于资金弱。','日线参考入场不是09:40承接确认，尚未验证竞价与分钟可成交；不代表超短完整策略胜率。','前复权参考路径，假设往返成本0.4个百分点；未验证真实涨跌停、停牌、整手、历史退市股票和组合资金。','各持有期存在不同缺失/阻塞样本，不直接凭最高正收益比例选择；缺失、阻塞保留状态不算零收益。','本轮完整涨停档案截止2026-06-05，未宣称覆盖2026全年；样本日期交集不证明每天全市场记录完整。'])
 report['script_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest();report['calendar_sha256']=hashlib.sha256(args.calendar.read_bytes()).hexdigest()

 if args.extended_holds:
  report['selected_from_training']=None
  report['decision']='延长持有期的探索性比较，不据此替换执行规则'
  report['rules']=report['rules'].replace('T+1/2/3收盘','T+1/2/3/5/10收盘')
  common=[]
  for split,_,_ in SPLITS:
   for shape in ('limit','lhb','lowboard'):
    paths={}
    for t in trades:
     if t['split']==split and t['policy'].startswith(shape+'_h'):
      paths.setdefault((t['signal_day'],t['code']),{})[int(t['policy'].split('_h')[1])]=t
    for holds in ((1,2,3,5),(1,2,3,5,10)):
     group=[p for p in paths.values() if all(p.get(h,{}).get('status')=='reference' for h in holds)]
     for h in holds:common.append(dict(split=split,shape=shape,holds=list(holds),hold=h,**metrics([p[h]['net_pct'] for p in group])))
  report['common_cohorts']=common
 out=ROOT/('data/research/limit_lhb_hold_study.json' if args.extended_holds else 'data/research/limit_lhb_iteration.json');data=json.dumps(report,ensure_ascii=False,indent=2);archive=out.parent/'sample_runs';archive.mkdir(exist_ok=True);(archive/(datetime.now().strftime('%Y%m%dT%H%M%S%f')+'-'+VERSION+'.json')).write_text(data);out.write_text(data)
 print(json.dumps({k:v for k,v in report.items() if k not in ('trades','limitations')},ensure_ascii=False,indent=2))
if __name__=='__main__':main()
