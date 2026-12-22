"""Study close-observed sector persistence with next-session-open references, never same-close exits."""
import sys,json,csv,io,zipfile,hashlib
from pathlib import Path
from collections import Counter,defaultdict
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'));sys.path.insert(0,str(ROOT/'scripts'))
from app.services.hot_sector_observation import decide,VERSION
from app.services.strategy_evidence import metrics
from expand_strategy_sample import calendar_read,good
from optimize_strategy_walkforward import tokens
LABELS={'fixed1':'固定下一交易日开盘','fixed3':'固定第3交易日开盘','fixed5':'固定第5交易日开盘','hot':'一次转弱退出','hot_confirm':'连续两日转弱退出'}

def simulate(r,policy,calendar,daily,context):
 day=r['day'];entry=r['entry_price'];i=calendar.index(day);trace=[];peak=entry;weak_streak=0
 for held in range(5):
  if i+held+1>=len(calendar):return {'status':'pending','trace':trace}
  d=calendar[i+held];nxt=calendar[i+held+1];b=daily.get(d)
  if not good(b):return {'status':'missing_daily','trace':trace}
  if held and (b.get('pc') is None or abs(b['pc']-daily[calendar[i+held-1]]['c'])>.021):return {'status':'adjustment_gap','trace':trace}
  peak=max(peak,b['c'])
  if policy.startswith('hot'):
   ctx=context(d);decision=decide(entry=entry,close=b['c'],peak_close=peak,held=held,**ctx)
   if decision['state'] in ('market_cooling','sector_cooling','core_weak'):
    weak_streak+=1
    if policy=='hot_confirm' and weak_streak<2:decision={'state':'observe','reason':'首次转弱仅记分歧，继续观察至下一收盘；个股风险仍优先'}
   elif decision['state']=='observe':weak_streak=0
   trace.append({'day':d,'state':decision['state'],'reason':decision['reason'],'weak_streak':weak_streak,**ctx})
   if decision['state']=='unknown':return {'status':'unknown_context','trace':trace}
   exit_now=decision['state']!='observe'
  else:
   exit_now=held==int(policy[-1])-1;decision={'state':'fixed','reason':LABELS[policy]}
  if not exit_now:continue
  # This price is observed only after the close-time decision above has been frozen.
  bnext=daily.get(nxt)
  if not good(bnext):return {'status':'missing_daily','trace':trace}
  if bnext.get('pc') is None or abs(bnext['pc']-b['c'])>.021:return {'status':'adjustment_gap','trace':trace}
  floor=.805 if r['code'].startswith(('300','301','688')) else .905
  if bnext['h']==bnext['l'] or bnext['o']<=b['c']*floor:return {'status':'blocked_proxy','trace':trace,'decision_day':d,'exit_day':nxt}
  return {'status':'reference','net_pct':round((bnext['o']/entry-1)*100-.4,4),'held':held+1,'decision_day':d,'exit_day':nxt,'exit_price':bnext['o'],'exit_reason':decision['state'],'trace':trace}
 return {'status':'pending','trace':trace}

def main():
 sourcepath=ROOT/'data/research/expanded_strategy_sample.json';raw=sourcepath.read_bytes();source=json.loads(raw);calendar=calendar_read(ROOT/'data/research/trade_calendar_for_research.json')
 pools=defaultdict(list)
 for r in source['daily_trades']:pools[r['day']].append(r)
 sectors=Counter((d,t) for d,rs in pools.items() for r in rs for t in tokens(r.get('sector')))
 z=zipfile.ZipFile('/srv/guanmai/market/stock/A股数据_zip/daily.zip');members={n.split('_')[0]:n for n in z.namelist()};cache={}
 def daily(code):
  if code in cache:return cache[code]
  bs={}
  if code in members:
   try:
    with z.open(members[code]) as f:
     for r in csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig')):
      d=r['日期']
      if not '2025-01-01'<=d<='2026-06-30':continue
      try:
       b={k:float(r[v]) for k,v in [('o','开盘'),('h','最高'),('l','最低'),('c','收盘')]};b['pc']=round(b['c']-float(r['涨跌额']),4);bs[d]=b
      except (TypeError,ValueError):continue
   except (zipfile.BadZipFile,UnicodeError,OSError):pass
  cache[code]=bs;return bs
 samples=[]
 candidates=[r for r in source['minute_trades'] if r['state']=='reconstructed' and r['features']['gate']=='confirmed' and r['day']<='2026-06-30']
 for n,r in enumerate(candidates):
  signal=r['signal_day'];themes=tokens(r.get('sector'));theme=max(sorted(themes),key=lambda t:sectors[(signal,t)],default=None)
  # Freeze theme and core names at signal close, not from subsequent winners.
  rs=[p for p in pools[signal] if theme in tokens(p.get('sector')) and p['code']!=r['code'] and isinstance(p.get('height'),(int,float)) and p['height']>0]
  leaders=[p['code'] for p in sorted(rs,key=lambda p:(-p['height'],p['code']))[:3]]
  signalidx=calendar.index(signal)
  def context(day):
   count=sectors[(day,theme)] if theme and day in pools else None
   peaksector=max((sectors[(d,theme)] for d in calendar[signalidx:calendar.index(day)+1] if d in pools),default=0) if theme else None
   strength=[]
   for code in leaders:
    b=daily(code).get(day)
    if not good(b) or not b.get('pc'):strength.append(None)
    else:strength.append(b['c']>=b['pc'] and b['c']>=b['o'])
   core=True if any(x is True for x in strength) else None if not strength or any(x is None for x in strength) else False
   return {'sector_count':count,'peak_sector_count':peaksector,'market_count':len(pools[day]) if day in pools else None,'initial_market_count':len(pools[signal]) if signal in pools else None,'core_strong':core}
  bs=daily(r['code']);paths={k:simulate(r,k,calendar,bs,context) for k in LABELS}
  samples.append({'day':r['day'],'signal_day':signal,'code':r['code'],'name':r['name'],'board':r['board'],'theme':theme,'leaders':leaders,'paths':paths})
  if n%300==0:print(n,'/',len(candidates),flush=True)
 z.close();summaries=[]
 for start,end,label in [('2025-01-01','2025-06-30','2025上半年'),('2025-07-01','2025-12-31','2025下半年'),('2026-01-01','2026-06-30','2026上半年')]:
  cohort=[r for r in samples if start<=r['day']<=end];common=[r for r in cohort if all(p['status']=='reference' and p['exit_day']<=end for p in r['paths'].values())]
  rows=[]
  for k in LABELS:
   paths=[r['paths'][k] for r in cohort];cp=[r['paths'][k] for r in common]
   rows.append({'policy':k,'label':LABELS[k],**metrics([p['net_pct'] for p in cp]),'mean_held':round(sum(p['held'] for p in cp)/len(cp),2) if cp else None,'statuses':dict(Counter(p['status'] for p in paths)),'exit_reasons':dict(Counter(p.get('exit_reason') for p in cp))})
  summaries.append({'period':label,'signals':len(cohort),'common_count':len(common),'rows':rows,'note':'五种退出均可核验且在本时间段内结束的相同样本，仍有排除偏差'})
 report={'version':VERSION,'generated_at':datetime.now().astimezone().isoformat(),'source_sha256':hashlib.sha256(raw).hexdigest(),'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'sample_count':len(samples),'summaries':summaries,'samples':samples,'automatic_activation':False,'limitations':['热点和核心股在信号日确定；后续不换成涨得最好的题材或龙头。核心仅为信号日连板排序前三只同题材其他股票，非真实龙头认定。','板块涨停≥2只且不低于此前观察峰值50%，市场涨停不少于信号日60%，至少一只核心收盘不低于前收且不低于开盘，才延长观察。','个股收盘较买价跌5%或较最高收盘回撤6%，优先安排退出，不被热点掩盖；最长第5交易日开盘参考退出。','使用当天盘后证据作判断，最早下一交易日开盘参考卖出；不利用当天收盘后才知道的信息假设当天卖出。','首次转弱和连续两天转弱并列比较；连续确认组首次仅观察，恢复强势后计数归零，个股风险及期限不延迟。','上述百分比是本轮固定研究假设，未按收益反复调参；日线触发只是收盘风险条件，不能保证盘中止损幅度。','涨停档案只是市场热度代理，不含完整涨跌家数、炸板率、跌停扩散及当时可获得性，不能称为完整市场择时。','缺少题材或核心数据时标未知，不自动宣称继续持有或按零收益；日线一致性是事后质量检查。','沿用历史分钟参考买点，退出为下一日开盘，成本0.4个百分点；整手、实际涨跌停和成交未完整验证，疑似受阻单列。','所有对照使用共同可评估样本，剔除受阻和缺失仍可能偏乐观；不是组合资金收益、未证明稳定盈利，未修改线上买入或卖出规则。']}
 out=ROOT/'data/research/hot_sector_exits.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));archive=out.parent/'hot_sector_runs';archive.mkdir(exist_ok=True);(archive/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes());print(json.dumps(summaries,ensure_ascii=False),flush=True)
if __name__=='__main__':main()
