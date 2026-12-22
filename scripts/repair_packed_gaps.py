"""Close dated 1m pack gaps only. Keep independent receipts and never upsample 5m."""
import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import csv
import hashlib
from zipfile import ZipFile

from dotenv import load_dotenv
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]
if __name__ == "__main__":
    load_dotenv(Path.home()/'.config/guanmai/runtime.env')

from app.chart_feed import local_zip, watch_minutes
from app.chart_feed.models import check_day
from app.chart_feed.partition_index import rows_fingerprint
from app.chart_feed.store import ParquetStore
from app.chart_feed.validation import validate_session
from app.liangmai.client import liangmai
from app.liangmai.bucket import history_lane
from app.market_hours import time_grid
from app.services.data_evidence import SH
from scripts.import_minute_warehouse import _rows_from_zip


def halted(code,day):
    path=Path(os.getenv("GUANMAI_SUSPENSIONS", "/srv/guanmai/market/base/A股交易基础数据/停复牌_每日更新"))
    data=path/day[:7]/("每日停复牌_"+day.replace("-","")+".csv")
    if not data.is_file():
        return False
    with data.open(encoding="utf-8-sig") as stream:
        return any(r["股票代码"].split(".")[0]==code and r["交易日期"]==day.replace("-","")
                   and r["停复牌类型"]=="停牌" and not r["停复牌时间段"] for r in csv.DictReader(stream))


def secondary(code, day):
    member, (_, monthly) = local_zip._folders(code, 1)
    market, annual = local_zip._year_folder(code, 1)
    for file, key in [(monthly/day[:7]/(day.replace('-', '')+'_1min.zip'),member),
                      (annual/(day[:4]+'_1min.zip'), market+code+'_'+day[:4]+'.csv')]:
        v = local_zip._version(file)
        if v:
            raw = local_zip._read(file,key,day,1,v)
            if local_zip._version(file)==v and len(raw)>=240:
                return _rows_from_zip(raw,code,day,'1m')
    return []


def closed_grid(rows,day):
    return {r['time'] for r in rows} >= {day+' '+t+':00' for t in time_grid(1)[1:]}


async def fill(store, code, day):
    path = store._path(code,day,'1m')
    if halted(code,day):
        return dict(status='suspended',calls=0)
    if path.exists():
        return dict(status='existing',calls=0)
    slots = [datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SH) for hm in time_grid(1)[1:]]
    calls = 0
    rows = []
    reason = 'no_bars'
    for start in range(0,240,60):
        span = slots[start:start+60]
        res = await watch_minutes.request(code,span,False,budget=20)
        calls += res.get('remoteCalls',1)
        if not res.get('ok'):
            reason = str(res.get('code'))[:32]
            break
        native = watch_minutes.decode(code,day,span,res,datetime.now(SH))
        if len(native.rows)!=60:
            reason = 'native_rows_' + str(len(native.rows))
            break
        rows.extend(native.rows)
    source = 'liangmai'
    if not closed_grid(rows,day):
        rows = secondary(code,day)
        source = 'netdisk_zip'
    now = datetime.now(SH)
    batch = validate_session(code,day,'1m',rows,now=now)
    if not closed_grid(batch.rows,day):
        return dict(status='missing',calls=calls,reason=reason)
    receipt = dict(origin=source, observed_kind='import_time', observed_at=now.isoformat(),
                   first_received='unknown', missing_only=True, content_hash=rows_fingerprint(batch.rows))
    batch.quality['observed_kind']='import_time'
    n=store.upsert(batch,missing_only=True,import_stamp=receipt)
    if not closed_grid(pq.ParquetFile(path).read(columns=['time']).to_pylist(),day):
        raise RuntimeError('incomplete readback')
    return dict(status='ready',source=source,rows=n,calls=calls,
                fallback=reason if source=='netdisk_zip' else None)


def bj_first(code,day,raw,ticks):
    # Only a witnessed OHLC may replace the inconsistent OHLC. Intraminute
    # prints are rounded, so never infer turnover by summing p*v.
    if not ticks or any(t.get('d')!=day or t.get('ts_code',code+'.BJ')!=code+'.BJ' for t in ticks):
        return None
    prints=[t for t in ticks if '09:30:00'<=t['t']<'09:31:00' and t['v']>0]
    if len(prints)<2 or any(a['t']>b['t'] for a,b in zip(prints,prints[1:])):
        return None
    prices=[float(t['p']) for t in prints]
    if raw['代码']!='bj'+code or raw['时间'].replace('/','-')!=day+' 09:31':
        return None
    o,c=float(raw['开盘价']),float(raw['收盘价'])
    if (prices[0]!=o or prices[-1]!=c or min(prices)<=0
            or abs(sum(t['v'] for t in prints)/100-float(raw['成交量']))>max(1,.005*float(raw['成交量']))):
        return None
    v,a=float(raw['成交量']),float(raw['成交额'])
    if v<=0 or not min(prices)-.011 <= a/(100*v) <= max(prices)+.011:
        return None
    return dict(code=code,date=day,time=day+' 09:31:00',frequency='1m',
        source='market_tick_bj_history',open=o,close=c,high=max(prices),low=min(prices),
        volume_lots=v,amount_yuan=a)


def restore_bj(store,code,day,tick_dir):
    """A single damaged minute never makes the other 239 prices unusable."""
    member,(folder,_)=local_zip._folders(code,1)
    path=folder/day[:7]/(day.replace('-','')+'_1min.zip')
    raw=local_zip._read(path,member,day,1,local_zip._version(path))
    rows=_rows_from_zip(raw,code,day,'1m')
    grid={day+' '+t+':00' for t in time_grid(1)[1:]}
    if not code.startswith('92') or halted(code,day) or grid-{r['time'] for r in rows}!={day+' 09:31:00'}:
        return None
    ticks=tick_dir/(code+'-'+day+'.ticks.json')
    extra={}
    if ticks.exists():
        with ZipFile(path) as src:
            first=next(r for r in csv.DictReader(src.read(member).decode('utf-8-sig').splitlines())
                       if r['时间'].endswith('09:31'))
        payload=ticks.read_bytes()
        restored=bj_first(code,day,first,json.loads(payload))
        if restored:
            rows.append(restored)
            extra=dict(tick_sha256=hashlib.sha256(payload).hexdigest(),price_evidence='market_tick_bj_history')
    batch=validate_session(code,day,'1m',rows,now=datetime.now(SH))
    receipt=dict(origin='netdisk_zip',observed_kind='import_time',observed_at=batch.quality['observed_at'],
                 first_received='unknown',missing_only=True,content_hash=rows_fingerprint(batch.rows),**extra)
    batch.quality['observed_kind']='import_time'
    prior=store._path(code,day,'1m')
    if prior.exists():
        have=set(pq.ParquetFile(prior).read(columns=['time']).column('time').to_pylist())
        if all(row['time'] in have for row in rows):
            return dict(day=day,code=code,added=0)
    added=store.upsert(batch,missing_only=True,import_stamp=receipt)
    return dict(day=day,code=code,added=added,missing=batch.quality['missing_times'],**extra)


async def main(days,tick_dir=None):
    store=ParquetStore()
    history_lane.set('historical')
    if not tick_dir:
        await liangmai.connect()
    try:
        for day in sorted(set(days)):
            if day>=datetime.now(SH).date().isoformat():
                raise ValueError('historical sessions only')
            pf=pq.ParquetFile(store.root/('date='+day)/'packed/1m.parquet')
            rec=json.loads(pf.schema_arrow.metadata[b'pack_receipt'])
            if rec['day']!=day:
                raise ValueError('mismatched receipt')
            for code in rec['gaps']:
                if tick_dir:
                    if code.startswith('92') and not store._path(code,day,'1m').is_file():
                        output=restore_bj(store,code,day,tick_dir)
                        if output:
                            print(json.dumps(output),flush=True)
                    continue
                try:
                    out=await fill(store,code,day)
                except Exception as exc:
                    out=dict(status='failed', reason=type(exc).__name__)
                print(json.dumps(dict(day=day,code=code,**out)),flush=True)
    finally:
        await liangmai.close()


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('days',nargs='+',type=check_day)
    cli.add_argument('--local-bj-ticks', type=Path, help='only validate and import saved BJ tick responses')
    args=cli.parse_args()
    asyncio.run(main(args.days,args.local_bj_ticks))
