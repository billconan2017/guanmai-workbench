"""Independent, daily-close trend research. No broker actions or simulated fills."""
import asyncio,json,sqlite3,time,math
from datetime import date,timedelta,datetime
from collections import Counter
from sqlalchemy import text
from app.database import engine
from app.services import daily_warehouse as dw
from app.services.market_session import stored_calendar
from app.services.data_evidence import SH
from app.liangmai.parsing import records,number,source_date

VERSION='trend-structure-v1'
RULES={'version':VERSION,'universe':'统一前复权日线仓库＋业务日线，独立于竞价排行',
 'signal':'只使用研究日前已完成日线，至少65个连续交易日；MA20>MA60，MA20抬升，收盘站上MA20，乖离不超过8%，20日均额≥1亿',
 'confirmation':'收盘结构候选；次日实时成交条件尚未核验，不能由评分直接判定买入',
 'exit':'研究失效线为MA20；收盘失守后从下一交易日观察退出，遵守T+1。尚未接入趋势自动模拟成交。',
 'evaluation':'独立比较后续1/3/5/10交易日收盘价格路径，非成交收益或胜率。',
 'stage':'研究版 · 未完成独立成交回测'}
_cache={};_lock=asyncio.Lock()

def structure(bars,day,sessions):
 expected=sorted({d for d in sessions if d<day})[-65:]
 clean={b.get('t'):b for b in bars if isinstance(b.get('t'),str) and b['t']<day}
 if len(expected)<65:return {'state':'missing','reason':'交易日历不足65日'}
 missing=[d for d in expected if d not in clean]
 if missing:return {'state':'missing','reason':'日线未覆盖至前一交易日','missing_count':len(missing),'latest':max(clean,default=None)}
 bs=[clean[d] for d in expected]
 for b in bs:
  p=[number(b.get(k)) for k in ('o','h','l','c')]
  if any(x is None or x<=0 for x in p) or not p[2]<=min(p[0],p[3])<=max(p[0],p[3])<=p[1]:return {'state':'invalid','reason':'日线价格结构异常'}
 closes=[float(b['c']) for b in bs];ma20=sum(closes[-20:])/20;ma60=sum(closes[-60:])/60;prior=sum(closes[-25:-5])/20
 high20=max(float(b['h']) for b in bs[-21:-1]);last=closes[-1];bias=(last/ma20-1)*100
 amounts=[number(b.get('a')) for b in bs[-20:]]
 amount=sum(amounts)/20 if all(a is not None and a>=0 for a in amounts) else None
 factors=[{'label':'均线排列','points':30 if ma20>ma60 else 0,'max':30},
          {'label':'均线方向','points':25 if ma20>prior else 0,'max':25},
          {'label':'收盘位置','points':25 if last>ma20 else 0,'max':25},
          {'label':'20日突破','points':20 if last>high20 else 0,'max':20}]
 score=sum(f['points'] for f in factors)
 reasons=[]
 if not ma20>ma60:reasons.append('MA20未站上MA60')
 if not ma20>prior:reasons.append('MA20尚未抬升')
 if not last>ma20:reasons.append('收盘未站上MA20')
 if bias>8:reasons.append('偏离MA20超过8%')
 if amount is None or amount<1e8:reasons.append('20日均额不足或缺失')
 return {'state':'candidate' if not reasons else 'excluded','reason':'；'.join(reasons) or '日线结构通过，等待独立入场核验',
  'score':score,'factors':factors,'price':last,'signal_date':expected[-1],'ma20':round(ma20,3),'ma60':round(ma60,3),
  'high20':high20,'bias_pct':round(bias,2),'amount20':amount,'pattern':'突破' if last>high20 else '趋势保持'}

def scan(day,sessions,names,overlays):
 path=dw.ROOT/'daily_unified.sqlite3';rows=[];seen=set()
 def add(code,bars,fetched_at,source):
  seen.add(code);result=structure(bars,day,sessions);name=names.get(code,code)
  if any(x in name.upper() for x in ('ST','退')):result.update(state='excluded',reason='风险名称标记')
  rows.append({'code':code,'name':name,'source':source,'fetched_at':fetched_at,**result})
 if path.exists():
  with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5) as c:
   for code,payload,fetched in c.execute("SELECT code,payload,fetched_at FROM series WHERE adjustment='f'"):
    bars=json.loads(payload);alt=overlays.get(code)
    before=lambda rs:max((str(b.get('t',''))[:10] for b in rs if str(b.get('t',''))[:10]<day),default='')
    if alt and before(alt['bars'])>before(bars):add(code,alt['bars'],alt['fetched_at'],'业务日线')
    else:add(code,bars,fetched,'统一日线')
 for code,alt in overlays.items():
  if code not in seen:add(code,alt['bars'],alt['fetched_at'],'业务日线')
 rows.sort(key=lambda r:(r['state']=='candidate',r.get('score',-1),r.get('amount20') or 0),reverse=True)
 return rows

async def report(day,refresh=False):
 if day>datetime.now(SH).date().isoformat():raise ValueError('不能研究未来日期')
 sessions=sorted(set(await stored_calendar()))
 path=dw.ROOT/'daily_unified.sqlite3';stamp=path.stat().st_mtime_ns if path.exists() else 0
 key=(day,stamp)
 async with _lock:
  cached=_cache.get(key)
  if not refresh and cached and time.monotonic()-cached[0]<60:return cached[1]
  async with engine.connect() as c:
   identity=(await c.execute(text("SELECT payload FROM wb_evidence WHERE api='basic_stock_list' AND status='ready' ORDER BY trade_date DESC LIMIT 1"))).scalar()
   histories=(await c.execute(text("SELECT DISTINCT ON (api) api,payload,fetched_at FROM wb_evidence WHERE api LIKE 'kline_history:%' AND status IN ('ready','local') AND trade_date<=:d ORDER BY api,trade_date DESC,fetched_at DESC"),{'d':day})).mappings().all()
  names={str(r.get('dm','')).split('.')[0]:str(r.get('mc','')) for r in records(identity)}
  overlays={r['api'].split(':')[-1]:{'bars':[{**b,'t':source_date(b.get('t')) or ''} for b in records(r['payload'])],'fetched_at':str(r['fetched_at'])} for r in histories}
  rows=await asyncio.to_thread(scan,day,sessions,names,overlays)
  result={'day':day,'cutoff':max((d for d in sessions if d<day),default=None),'rules':RULES,'rows':rows,'counts':dict(Counter(r['state'] for r in rows)),
          'total':len(rows),'note':'当前保存股票范围的结构研究；历史日期为事后重建，未验证历史存续股票全覆盖。日线评分不与未复权实时价格混算。'}
  _cache.clear();_cache[key]=(time.monotonic(),result)
  return result

def price_paths(code,signal_day,through,sessions):
 packet=dw.read_series(code,(date.fromisoformat(through)+timedelta(days=1)).isoformat())
 bars={b['t']:b for b in (packet or {}).get('items',[])}
 base=number(bars.get(signal_day,{}).get('c'))
 future=sorted({d for d in sessions if d>signal_day})
 result=[]
 for hold in (1,3,5,10):
  target=future[hold-1] if len(future)>=hold else None
  price=number(bars.get(target,{}).get('c')) if target and target<=through else None
  result.append({'sessions':hold,'date':target,'change_pct':round((price/base-1)*100,2) if price and base else None})
 return {'items':result,'basis':'同一复权序列的信号日收盘→后续收盘价格路径；不含成交假设、费用或持仓收益'}
