"""Import end-labelled, unadjusted mainland minute zips, one atomic pack per session.

No strategy inputs, no database writes. All receipts are import-time only. A
point-in-time simulation must never infer an earlier receipt from ZIP mtime.
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from datetime import datetime
from zipfile import ZipFile

import duckdb
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.chart_feed.local_zip import DEFAULT_ROOT
from app.chart_feed.models import check_day
from app.chart_feed.store import ParquetStore, _SCHEMA
from app.market_hours import time_grid
from app.services.data_evidence import SH

GRID = time_grid(1)
FIELDS = ['时间','代码','开盘价','最高价','最低价','收盘价','成交量','成交额']
VERSION = 3


def archives(base, day):
    name = day.replace('-', '') + '_1min.zip'
    for market, legacy in [('沪深股票', '沪深'), ('北交所股票', '京市')]:
        choices = [base/market/'每日更新'/'1分钟', base/('A股_分时数据_'+legacy)/'1分钟_按月归档']
        src = next((folder/day[:7]/name for folder in choices if (folder/day[:7]/name).is_file()), None)
        if src:
            yield src


def read_members(paths, targets):
    buf = io.BytesIO()
    header = None
    members = []
    lens = []
    for path in paths:
        with ZipFile(path) as z:
            for f in z.infolist():
                if not re.fullmatch(r'(sh|sz|bj)[0-9]{6}\.csv', f.filename) or f.filename[2:8] not in targets:
                    continue
                if f.file_size > 1024*1024:
                    raise ValueError('invalid member size')
                top, _, body = z.read(f).partition(b'\n')
                fields = next(csv.reader([top.decode('utf-8-sig').strip()]))
                if header is None:
                    header = fields
                if header != fields:
                    raise ValueError('schema mismatch')
                body = body.strip()
                if body:
                    buf.write(body + b'\n')
                    members.append(f.filename[:-4])
                    lens.append(body.count(b'\n') + 1)
    if not members:
        raise ValueError('no matching CSV')
    cols = {v:pa.float64() for v in FIELDS[2:]}
    cols.update({'时间':pa.string(), '代码':pa.string()})
    tbl = pacsv.read_csv(pa.BufferReader(buf.getbuffer()), read_options=pacsv.ReadOptions(column_names=header),
                         convert_options=pacsv.ConvertOptions(column_types=cols, include_columns=FIELDS))
    from itertools import chain, repeat
    return tbl.append_column('member', pa.array(chain.from_iterable(map(repeat,members,lens))))


def validated(con, tbl, day, part=None, reference=None):
    con.register('archive_csv', tbl)
    # Apply the same lots-vs-shares sanity test as liangmai.bar_units. Never
    # infer a price, minute, or stock identity from adjacent rows.
    con.execute("""
      create temp table parsed as
      select substr(member,3) as code, substr("时间",12,5) as slot,
        "开盘价" o,"最高价" h,"最低价" l,"收盘价" c,"成交量" v,"成交额" a
      from archive_csv
      where member=lower("代码")
        and regexp_matches(member,'^(sh(60|68)|sz(00|30)|bj(43|83|87|88|92))[0-9]{4}$')
        and replace(left("时间",10),'/','-')=? and substr("时间",11,1)=' '
        and substr("时间",17) in ('',':00') and slot in (select unnest(?))
        and isfinite(o) and isfinite(h) and isfinite(l) and isfinite(c)
        and l>0 and l<=least(o,c) and h>=greatest(o,c)
    """, [day, GRID])
    con.execute("""
       create temp table valid as
       select code, count(*) filter(where slot<>'09:30') as n,
         (count(*) filter(where a>0 and v>0 and
              abs(a/(100*v)-(h+l)/2)<=(h-l)/2+.011+h*.5/v) >=
           .9*nullif(count(*) filter(where a>0 and v>0),0)) as unit_ok
       from parsed group by code having count(*)=count(distinct slot)
    """)
    # STAR/BJ odd lots can break the half-lot test. Accept those quantities
    # only with an independent sum against the existing native 48 bars.
    if part is not None:
        bad = [str(part/(r[0]+'-5m.parquet')) for r in con.execute(
            'select code from valid where unit_ok is not true and n=240').fetchall()]
        bad = [path for path in bad if Path(path).is_file()]
        if bad:
            con.execute("""
               update valid set unit_ok=true from
                 (select code,sum(v) lots,sum(a) yuan from parsed group by code
                  having count(v)=count(*) and count(a)=count(*) and min(v)>=0 and min(a)>=0) m
               join (select code,sum(volume_lots) lots,sum(amount_yuan) yuan
                     from read_parquet(?, hive_partitioning=false)
                     where date=? and time[:10]=? and frequency='5m'
                     group by code having count(*)=48 and count(distinct time)=48
                       and count(volume_lots)=48 and count(amount_yuan)=48) b using(code)
               where valid.code=m.code and m.lots=b.lots and abs(m.yuan-b.yuan)<=greatest(48,b.yuan*1e-6)
            """, [bad,day,day])
    # A whole-lot rounded volume may still differ by <1 lot from the
    # exchange total. Verify only its unit with the isolated, unadjusted daily
    # file. Do not replace a single price, minute, or value with daily data.
    if reference:
        midnight = int(datetime.fromisoformat(day).replace(tzinfo=SH).timestamp()*1000)
        con.execute("""
           update valid set unit_ok=true from
            (select code,sum(v) lots,sum(a) yuan from parsed group by code
             having count(v)=count(*) and count(a)=count(*) and min(v)>=0 and min(a)>=0) m
            join (select left(thscode,6) code, volume/100.0 lots, turnover yuan
                  from read_parquet(?,hive_partitioning=false)
                  where date_ms=? and volume>0 and turnover>0
                    and regexp_full_match(thscode,'[0-9]{6}[.](SH|SZ|BJ)')) d using(code)
            where valid.code=m.code and valid.unit_ok is not true and m.lots>0
              and abs(m.lots-d.lots)<=1 and abs(m.yuan-d.yuan)<=greatest(241,d.yuan*1e-6)
        """,[str(reference),midnight])
    # Never let a short archive series replace a complete native 5m history.
    return con.sql("""
      select code, ? as date, ?||' '||slot||':00' as time, '1m' as frequency,
        'netdisk_zip' as source, o,h,l,c,null::double as pc,
        if(unit_ok and isfinite(v) and v>=0 and (v=0)=(a=0),v,null) as vol,
        if(unit_ok and isfinite(a) and a>=0 and (v=0)=(a=0),a,null) as amt,
        null::double as ca,null::double as cv,null::double as avg_px
      from parsed join valid using(code) where n=240 order by code, slot
    """, params=[day, day]).to_arrow_table().rename_columns(_SCHEMA.names).cast(_SCHEMA)


def pack(day, root, base, reference=None):
    check_day(day)
    if day >= datetime.now(SH).date().isoformat():
        raise ValueError("only closed historical sessions")
    part = root/('date='+day)
    targets = {f.name[:6] for f in part.glob('??????-5m.parquet') if f.name[:6].isdigit()}
    if reference:
        # Supplement the 5m roster with volume-positive securities missed by the
        # original importer. The daily file provides identifiers, not minutes.
        midnight = int(datetime.fromisoformat(day).replace(tzinfo=SH).timestamp()*1000)
        with duckdb.connect(config={'threads': 2}) as db:
            targets.update(code for code, in db.execute('''
                select left(thscode,6) from read_parquet(?,hive_partitioning=false)
                where date_ms=? and volume>0 and turnover>0
                  and regexp_full_match(thscode,'[0-9]{6}[.](SH|SZ|BJ)')
            ''',[str(reference),midnight]).fetchall())
    paths = list(archives(base, day))
    if not paths or not targets:
        raise FileNotFoundError(day)
    out = part/'packed'/'1m.parquet'
    out.parent.mkdir(exist_ok=True, mode=0o700)
    with (out.parent/'writer.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        checks = [hashlib.sha256(f.read_bytes()).hexdigest() for f in paths]
        fingerprint = hashlib.sha256(json.dumps([VERSION,checks,sorted(targets),reference.name if reference else None]).encode()).hexdigest()
        old = None
        if out.exists():
            old = json.loads(pq.ParquetFile(out).schema_arrow.metadata[b'pack_receipt'])
            if old['fingerprint'] == fingerprint:
                return dict(old, skipped=True)
        with duckdb.connect(config={'threads':2, 'memory_limit':'1800MB'}) as con:
            con.execute('SET enable_progress_bar=false')
            table = validated(con, read_members(paths, targets), day, part, reference)
            accepted = set(x[0] for x in con.execute("select code from valid where n=240").fetchall())
            if not accepted or (old and not (targets-set(old['gaps'])).issubset(accepted)):
                raise ValueError('coverage regression')
            if checks != [hashlib.sha256(f.read_bytes()).hexdigest() for f in paths]:
                raise ValueError('archive changed during scan')
            receipt = dict(day=day, origin='netdisk_zip', adjustment='n', clock='import_time',
                observed_at=datetime.now(SH).isoformat(), fingerprint=fingerprint, hashes=checks,
                symbols=len(accepted), target=len(targets), rows=table.num_rows, gaps=sorted(targets-accepted),
                unit_reference=reference.stem if reference else None,
                volume_unverified=table.column('volume_lots').null_count)
            schema = {b'pack_receipt':json.dumps(receipt).encode()}
            with tempfile.NamedTemporaryFile(dir=out.parent, delete=False) as f:
                tmp = Path(f.name)
            try:
                pq.write_table(table.replace_schema_metadata(schema), tmp, row_group_size=8192,
                               compression='zstd', write_statistics=True)
                # Independent, unfiltered on-disk check: date, identity, unique grid.
                valid = con.execute("""
                    select code, count(distinct time) filter(where substr(time,12,5)<>'09:30') n,
                           count(*)=count(distinct time) and bool_and(date=? and time[:10]=?
                               and frequency='1m' and source='netdisk_zip') ok
                    from read_parquet(?,hive_partitioning=false) group by code
                """,[day,day,str(tmp)]).fetchall()
                if {c for c,n,ok in valid if n==240 and ok} != accepted or len(valid)!=len(accepted):
                    raise ValueError('read-back failed')
                with tmp.open('rb') as f:
                    os.fsync(f.fileno())
                os.replace(tmp,out)
                fd = os.open(out.parent, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                tmp.unlink(missing_ok=True)
        return receipt


def job(task):
    day, root, base, reference = task
    pa.set_cpu_count(2)
    try:
        return pack(day, root, base, reference)
    except Exception as exc:
        return dict(day=day, error=type(exc).__name__, detail=str(exc)[:180])


if __name__ == '__main__':
    import multiprocessing
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('days', nargs='+', type=check_day)
    parser.add_argument('--workers',type=int,choices=range(1,5),default=2)
    parser.add_argument('--unit-reference', type=Path, help='verified daily-k base index, for unit checks only')
    args = parser.parse_args()
    if args.unit_reference and hashlib.sha256(args.unit_reference.read_bytes()).hexdigest()!=args.unit_reference.stem:
        parser.error('daily index checksum mismatch')
    tasks = [(d,ParquetStore().root,Path(os.getenv('GUANMAI_MINUTE_ZIP_ROOT',DEFAULT_ROOT)),args.unit_reference)
             for d in sorted(set(args.days), reverse=True)]
    errors = 0
    with multiprocessing.get_context('spawn').Pool(args.workers, maxtasksperchild=12) as pool:
        for record in pool.imap_unordered(job,tasks):
            print(json.dumps(record,ensure_ascii=False),flush=True)
            errors += int('error' in record)
    sys.exit(bool(errors))
