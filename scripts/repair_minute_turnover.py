"""Reconcile missing 1m quantity fields locally. Dry-run unless --publish.

The raw import, trades and receipt clocks remain immutable. Rolls use (09:30,
09:35] with the opening print added to the first daily bucket. Never derive
shares by splitting a 5m or daily amount. No network access.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
from datetime import datetime
import fcntl
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import sys
import tempfile
from zipfile import ZipFile

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.adapters.fuyao import full_code
from app.chart_feed import turnover as tv
from app.chart_feed.local_zip import DEFAULT_ROOT
from app.chart_feed.models import check_day
from app.chart_feed.store import ParquetStore
from app.market_hours import time_grid
from app.services.data_evidence import SH

GRID=time_grid(1)
GROUP={hm:time_grid(5)[max(i-1,0)//5] for i,hm in enumerate(GRID)}
BUCKETS={end:[hm for hm in GRID if GROUP[hm]==end] for end in time_grid(5)}


def archive(base,day,bj,step):
    recent,old=('北交所股票','京市') if bj else ('沪深股票','沪深')
    for folder in (base/recent/'每日更新'/f'{step}分钟',base/('A股_分时数据_'+old)/f'{step}分钟_按月归档'):
        path=folder/day[:7]/(day.replace('-','')+f'_{step}min.zip')
        if path.is_file():
            return path


def native(z,code,day,grid):
    sym=full_code(code)
    ticker=sym[-2:].lower()+code
    try:
        buf=z.read(ticker+'.csv')
    except KeyError:
        return {}
    try:
        txt=buf.decode('utf-8-sig')
    except UnicodeDecodeError:
        txt=buf.decode('gb18030')
    reader=csv.reader(txt.splitlines())
    header=next(reader,[])
    keys=[header.index(k) for k in ['时间','代码','开盘价','最高价','最低价','收盘价','成交量','成交额']]
    out={}
    for row in reader:
        stamp,stock,*fields=[row[k] for k in keys]
        hm=stamp[11:16]
        if (stamp[:10].replace('/','-')!=day or stamp[10:11]!=' ' or stamp[16:] not in ('',':00')
                or stock.lower()!=ticker or hm not in grid or hm in out):
            return {}
        values=tuple(map(float,fields))
        if not all(map(isfinite,values)) or min(values[4:])<0:
            return {}
        out[hm]=values
    return out


def shape(rows):
    return (rows[0][0],max(x[1] for x in rows),min(x[2] for x in rows),rows[-1][3])


def valid_price(bar):
    o,h,l,c=bar[:4]
    return 0<l<=min(o,c)<=max(o,c)<=h


def resolve(day,code,holes,one,five,ref):
    """Cross-check both quantities and prices. Totals only validate, never replace."""
    if len(one)!=241 or len(five)!=48:
        return []
    seq=[one[t] for t in GRID]
    if not any(r[4]>0 and r[5]>0 for r in seq):
        return []
    dv=da=False
    if ref:
        dv=abs(sum(r[4] for r in seq)-ref[4]/100)<=.50001
        da=abs(sum(r[5] for r in seq)-ref[5])<=max(241,ref[5]*1e-6)
        if not dv and not da and shape(seq)!=ref[:4]:
            return []
    patches=[]
    for end in {GROUP[hm] for hm in holes}:
        times=BUCKETS[end]
        rows=[one[k] for k in times]
        b=five[end]
        same=valid_price(b) and all(map(valid_price,rows)) and shape(rows)==b[:4]
        match_v=same and sum(x[4] for x in rows)==b[4]
        match_a=same and abs(sum(x[5] for x in rows)-b[5])<=max(len(rows)+1,b[5]*1e-6)
        if not dv and ref and end=='15:00':
            continue
        if not match_v or not (match_a or (dv and da)):
            continue
        for hm in times:
            if hm not in holes:
                continue
            price,source=holes[hm]
            bar=one[hm]
            if price!=bar[:4]:
                continue
            proof=tv.check_values(bar,b,bucket_volume=match_v,bucket_amount=match_a,
                                  day_volume=dv,day_amount=da)
            if proof is None:
                continue
            lots,yuan,kind,candidate=proof
            patches.append(dict(code=code,time=f'{day} {hm}:00',source=source,kind=kind,
               **dict(zip(tv.PRICES,price)),volume_lots=lots,amount_yuan=yuan,reported_lots=bar[4],
               reported_yuan=bar[5],bucket_lots=b[4] if match_a else None,
               bucket_yuan=b[5] if match_a else None,candidate_shares=candidate))
    return patches


def read_holes(con,part,day,singles,pack):
    sql="""select code,time,open,high,low,close,source,volume_lots,amount_yuan
        from read_parquet(?,hive_partitioning=false) where date=? and frequency='1m' and time[:10]=?"""
    con.execute('create or replace temp table p as '+sql+' and volume_lots is null and amount_yuan is null',[str(pack),day,day])
    if singles:
        con.execute('create or replace temp table s as '+sql, [list(map(str,singles)),day,day])
        con.execute('create or replace temp view bars as select * from s union all select p.* from p anti join s using(code,time)')
    else:
        con.execute('create or replace temp view bars as select * from p')
    result=defaultdict(dict)
    for code,t,o,h,l,c,src in con.execute("""select code,time,open,high,low,close,source from bars
         where volume_lots is null and amount_yuan is null""").fetchall():
        if t[11:16] in GROUP and t[16:]==':00':
            result[code][t[11:16]]=((o,h,l,c),src)
    return result


def write_file(path,table,meta):
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp=Path(f.name)
    try:
        pq.write_table(table.replace_schema_metadata({b'turnover_receipt':json.dumps(meta).encode()}),
                       tmp,compression='zstd',row_group_size=4096)
        saved=pq.ParquetFile(tmp)
        tv.receipt(saved,meta['day'])
        if not saved.read().equals(table):
            raise IOError('correction readback mismatch')
        with tmp.open('rb') as f:
            os.fsync(f.fileno())
        os.replace(tmp,path)
        directory=os.open(path.parent,os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def repair(con,root,base,day,refs,publish=False):
    check_day(day)
    if day>=datetime.now(SH).date().isoformat():
        raise ValueError('historical days only')
    part=root/('date='+day)
    path=tv.path_for(root,day)
    pack=part/'packed/1m.parquet'
    sources=[pack,*sorted(part.glob('??????-1m.parquet'))]
    versions=[tv.signature(p) for p in sources]
    holes=read_holes(con,part,day,sources[1:],pack)
    patches=[]
    archives=[]
    for bj in (False, True):
        codes=[c for c in holes if c.startswith(('4','8','92'))==bj]
        if not codes:
            continue
        files=[archive(base,day,bj,s) for s in (1,5)]
        if not all(files):
            raise FileNotFoundError(f'{day} missing archive')
        archives.extend(files)
        states=[tv.signature(p) for p in files]
        with ZipFile(files[0]) as one,ZipFile(files[1]) as five:
            for code in sorted(codes):
                patches+=resolve(day,code,holes[code],native(one,code,day,GROUP),
                                 native(five,code,day,BUCKETS),refs.get(full_code(code)))
        if [tv.signature(p) for p in files]!=states:
            raise ValueError('archive changed')
    patches.sort(key=lambda x:(x['code'],x['time']))
    counts=Counter(p['kind'] for p in patches if p['time'][11:16]!='09:30')
    summary=dict(day=day,count=len(patches),continuous=sum(counts.values()),kinds=counts,
                 bounded=sum(p['candidate_shares'] is not None for p in patches))
    if not publish:
        return summary
    fp=hashlib.sha256(json.dumps(patches,sort_keys=True,allow_nan=False).encode()).hexdigest()
    table=pa.Table.from_pylist(patches,schema=tv.SCHEMA)
    with (path.parent/'writer.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if versions!=[tv.signature(p) for p in sources]:
            raise ValueError('input changed')
        if path.exists():
            old=pq.ParquetFile(path)
            prior=tv.receipt(old,day)
            if fp==prior['fingerprint'] and old.read().equals(table):
                return dict(summary,skipped=True)
            oldkeys={(p['code'],p['time']) for p in old.read().to_pylist()}
            if oldkeys-set((p['code'],p['time']) for p in patches):
                raise ValueError('repair would lose evidence')
        meta=dict(**summary,grade='import_time',adjustment='n',observed_at=datetime.now(SH).isoformat(),
                  fingerprint=fp,pack=versions[0],archives=[hashlib.sha256(p.read_bytes()).hexdigest() for p in archives])
        write_file(path,table,meta)
    return dict(summary,skipped=False)


def run(days,publish):
    root=ParquetStore().root
    base=Path(os.getenv('GUANMAI_MINUTE_ZIP_ROOT',DEFAULT_ROOT))
    daily=root.parent/'fuyao_daily'
    data=json.loads((daily/'manifest.json').read_text())['datasets']
    with duckdb.connect(config={'threads':4,'memory_limit':'1300MB'}) as con:
        con.execute('set enable_progress_bar=false')
        for day in sorted(set(days)):
            ref={}
            ms=int(datetime.fromisoformat(day).replace(tzinfo=SH).timestamp()*1000)
            for k in ['daily-k','daily-k-10d']:
                if not data[k].get('index'):
                    continue
                rows=con.execute("""select thscode,open_price,high_price,low_price,close_price,volume,turnover
                   from read_parquet(?,hive_partitioning=false) where date_ms=?""",[str(daily/data[k]['index']),ms])
                ref.update({r[0]:r[1:] for r in rows.fetchall()})
            print(json.dumps(repair(con,root,base,day,ref,publish)),flush=True)


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('days',nargs='+',type=check_day)
    cli.add_argument('--publish',action='store_true')
    args=cli.parse_args()
    run(args.days,args.publish)
