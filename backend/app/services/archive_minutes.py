"""Read bounded local archives without rewriting sources or inventing VWAP."""
import csv,io,re,zipfile
from pathlib import Path
from datetime import date
from app.liangmai.parsing import number

FIELDS={'open':('open','开盘价'),'high':('high','最高价'),'low':('low','最低价'),'close':('close','收盘价'),
        'volume':('volume','成交量'),'amount':('amount','成交额')}

def normalize(rows,code,day):
    parsed={};invalid=0;conflict=False
    for raw in rows:
        stamp=str(raw.get('时间') or '')
        actual=str(raw.get('trade_date') or stamp.split(' ')[0]).replace('/','-')
        actual='-'.join(p.zfill(2) if i else p for i,p in enumerate(actual.split('-')))
        raw_code=str(raw.get('code') or raw.get('代码') or '')
        found=re.search(r'\d{6}',raw_code)
        hm=str(raw.get('time') or (stamp.split(' ')[-1] if ' ' in stamp else ''))[:5]
        if actual!=day or not found or found[0]!=code or not re.fullmatch(r'\d{2}:\d{2}',hm):invalid+=1;continue
        if not '09:30'<=hm<'10:00':continue
        b={'time':hm,'code':code,'trade_date':day}
        for key,names in FIELDS.items():b[key]=next((number(raw.get(k)) for k in names if raw.get(k) is not None),None)
        if any(b[k] is None or b[k]<=0 for k in ('open','high','low','close')) or not b['low']<=min(b['open'],b['close'])<=max(b['open'],b['close'])<=b['high']:
            invalid+=1;continue
        if hm in parsed and parsed[hm]!=b:conflict=True
        parsed[hm]=b
    bars=[parsed[t] for t in sorted(parsed)]
    # Old Parquet builder populated avg=close. Never reuse that column.
    scales=[]
    for scale in (1,100):
        if bars and all(b['volume'] is not None and b['amount'] is not None and b['volume']>=0 and b['amount']>=0 and
            ((b['volume']==0 and b['amount']==0) or (b['volume']>0 and b['low']-.02<=b['amount']/b['volume']/scale<=b['high']+.02)) for b in bars):scales.append(scale)
    scale=scales[0] if len(scales)==1 else None
    total_amount=total_volume=0;continuous=True
    for i,b in enumerate(bars):
        minute=int(b['time'][:2])*60+int(b['time'][3:]);continuous &= minute==570+i
        total_amount+=b['amount'] or 0;total_volume+=(b['volume'] or 0)*(scale or 1)
        b.update(price=b['close'],avg=total_amount/total_volume if scale and continuous and total_volume>0 else None)
    return {'items':[] if conflict else bars,'invalid_rows':invalid,'duplicate_conflict':conflict,'volume_scale':scale,
            'avg_basis':'cumulative_amount/verified_volume' if scale else 'unavailable','raw_avg_ignored':True}

class ArchiveMinutes:
    def __init__(self,archive_root,parquet_root):
        self.archive=Path(archive_root);self.parquet=Path(parquet_root)
    def day(self,day,codes):
        date.fromisoformat(day)
        codes=sorted(set(codes))
        if any(not re.fullmatch(r'\d{6}',c) for c in codes):raise ValueError('Invalid stock code')
        zip_path=self.archive/'A股分钟数据/A股_分时数据_沪深/1分钟_按月归档'/day[:7]/(day.replace('-','')+'_1min.zip')
        parquet_path=self.parquet/'period=1'/('trade_date='+day)/'part.parquet'
        raw={};hot={}
        if zip_path.is_file():
            with zipfile.ZipFile(zip_path) as z:
                members={Path(n).name:n for n in z.namelist()}
                for code in codes:
                    name=('sh' if code.startswith('6') else 'sz')+code+'.csv'
                    if name in members:
                        with z.open(members[name]) as f:raw[code]=normalize(list(csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig'))),code,day)
        if parquet_path.is_file():
            import pyarrow.parquet as pq
            full=[c+('.SH' if c.startswith('6') else '.SZ') for c in codes]
            rows=pq.read_table(parquet_path,partitioning=None,filters=[('code','in',codes+full),('time','>=','09:30'),('time','<','10:00')]).to_pylist()
            groups={c:[] for c in codes}
            for row in rows:
                key=str(row['code']).split('.')[0]
                if key in groups:groups[key].append(row)
            hot={c:normalize(rs,c,day) for c,rs in groups.items() if rs}
        result={}
        for code in codes:
            packet=raw.get(code) or hot.get(code) or {'items':[]}
            source='archive_zip' if code in raw else 'parquet' if code in hot else 'missing'
            mismatch=False
            if code in raw and code in hot:
                a=raw[code]['items'];b=hot[code]['items']
                mismatch=a!=b
            result[code]={**packet,'source':source,'crosscheck':'conflict' if mismatch else 'matched' if code in raw and code in hot else 'single_source',
                          'status':'conflict' if mismatch or packet.get('duplicate_conflict') else 'ready' if packet['items'] else 'missing'}
            if mismatch:result[code]['items']=[]
        return result
