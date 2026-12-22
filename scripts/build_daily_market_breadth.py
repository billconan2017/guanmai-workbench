"""Read-only archive census, distinct codes per day, used at previous close only."""
import json,csv,io,zipfile,math,re,hashlib
from pathlib import Path
from collections import defaultdict
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1]

def valid(raw):
 try:
  o,h,l,c,chg=[float(raw[k]) for k in ('开盘','最高','最低','收盘','涨跌额')];pc=c-chg;v=float(raw.get('成交量') or 0)
 except (KeyError,ValueError,TypeError):return None
 if not all(math.isfinite(x) for x in (o,h,l,c,pc,v)) or min(o,h,l,c,pc)<=0 or v<=0 or not l<=min(o,c)<=max(o,c)<=h:return None
 return (c/pc-1)*100

def main():
 path=Path('/srv/guanmai/market/stock/A股数据_zip/daily.zip');groups=defaultdict(dict);errors=[]
 with zipfile.ZipFile(path) as z:
  members=sorted(n for n in z.namelist() if re.fullmatch(r'(?:000|001|002|003|300|301|600|601|603|605|688)\d{3}_daily.csv',n))
  for i,name in enumerate(members):
   code=name[:6];seen={}
   try:
    with z.open(name) as f:
     for row in csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig')):
      day=row.get('日期','')
      if not '2025-01-01'<=day<='2026-06-30':continue
      pct=valid(row)
      if pct is None:continue
      if day in seen and seen[day]!=pct:seen[day]=None
      elif day not in seen:seen[day]=pct
   except (zipfile.BadZipFile,UnicodeError,OSError):errors.append(code);continue
   for d,p in seen.items():
    if p is not None:groups[d][code]=p
   if i%1000==0:print(i,'/',len(members),flush=True)
 days={}
 for d,rs in sorted(groups.items()):
  vals=sorted(rs.values());n=len(vals);days[d]={'sample':n,'up':sum(x>0 for x in vals),'down':sum(x<0 for x in vals),'flat':sum(x==0 for x in vals),'advance_pct':round(sum(x>0 for x in vals)/n*100,4),'drop5_pct':round(sum(x<=-5 for x in vals)/n*100,4),'median_pct':round((vals[(n-1)//2]+vals[n//2])/2,4),'ready':n>=3000}
 report={'version':'daily-breadth-v1','generated_at':datetime.now().astimezone().isoformat(),'archive_bytes':path.stat().st_size,'archive_mtime_ns':path.stat().st_mtime_ns,'codes_read':len(members),'errors':errors,'days':days,'limitations':['历史归档股票集合，非当日交易所全量证券清单，仍有存续与缺失偏差。','每天只计价格有效且成交量为正的沪深股票，按代码去重；不要求未来仍上市。','涨跌幅根据当日收盘及涨跌额重建前收，未知或冲突排除；仅作前一交易日盘后特征，不用于回填盘中已知信息。']}
 p=ROOT/'data/research/daily_market_breadth.json';p.write_text(json.dumps(report,ensure_ascii=False,indent=2));print('days',len(days),'sample range',min(x['sample'] for x in days.values()),max(x['sample'] for x in days.values()))
if __name__=='__main__':main()
