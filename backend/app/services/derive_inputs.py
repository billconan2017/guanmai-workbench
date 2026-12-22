"""Read a partition once. A native 5m series can draw a chart but never proves 1m coverage."""
from pathlib import Path
from datetime import datetime
import json
import pyarrow.parquet as pq
import pyarrow as pa
from app.market_hours import time_grid

VERSION = 7


def overlay_version(day, root):
    if not (root / 'merge.sqlite3').is_file():
        return ''
    from app.services.merge_sources import fingerprint
    return fingerprint(day, root=root)


def _input(con, part, day, frequency, name, paths=None):
    if paths is None:
        paths = [str(p) for p in part.glob(f'*-{frequency}.parquet')]
    if not paths:
        con.execute(f"""create temp table {name} (code varchar, time varchar, open double,
                     high double, low double, close double, volume_lots double, amount_yuan double,
                     source varchar)""")
        return
    # Reading from a validated day directory alone is insufficient. Check each
    # row's date as well (older trial packs contained more than one session).
    con.execute(f"""create temp table {name} as
        select code, time, open, high, low, close, volume_lots, amount_yuan, source
        from read_parquet(?, hive_partitioning=false)
        where date=? and frequency=? and substr(time,1,10)=?
        and substr(time,12,5) in (select unnest(?)) and substr(time,17)=':00'
        and regexp_full_match(code, '[0-9]{{6}}') and low>0
        and low<=least(open,close) and high>=greatest(open,close)
        and open is not null and close is not null""",
        [paths,day,frequency,day,time_grid(1 if frequency=='1m' else 5)])
    if con.execute(f'select 1 from {name} group by code,time having count(*)>1 limit 1').fetchone():
        raise ValueError(f'{day} {frequency} 重复分钟，保留原分区待核对')


def _check_five_lots(con):
    """Confirm a period total without assigning volume to a single unknown minute.

    09:30 belongs to the opening bucket. Only use a measured native total if
    the exact set of 1m rows rolls up to both amounts and lots, including all
    reported rounded-zero slots. The raw minutes and VWAP stay untouched.
    """
    con.execute("""
        create temp table five_confirmed as
        with m as (
            select i.code,i.time,i.volume_lots,i.amount_yuan,b.bucket_lots,b.bucket_yuan,
                cast(substr(i.time,12,2) as int)*60+cast(substr(i.time,15,2) as int) as minute_id,
                if(minute_id<=690,570,780) as base,
                base+greatest(0,(minute_id-base-1)//5)*5 as start_min
            from inputs i left join rounded b using(code,time)
            where i.code in (select code from rounded) and i.width=1
        ), groups_ok as (
            select code,start_min from m group by code,start_min
            having count(*)=if(start_min=570,6,5) and count(amount_yuan)=count(*)
            and count(volume_lots)+count(bucket_lots)=count(*) and count(bucket_lots)>0
            and min(bucket_lots)=max(bucket_lots) and min(bucket_yuan)=max(bucket_yuan)
            and sum(volume_lots)=max(bucket_lots) and max(bucket_lots)>0
            and abs(sum(amount_yuan)-max(bucket_yuan))<=greatest(count(*)+1,max(bucket_yuan)*1e-6)
        )
        select m.code,m.time from m join groups_ok using(code,start_min)
        where m.volume_lots is null and m.bucket_lots is not null
    """)
    con.execute("""update inputs i set bucket_confirmed=true from five_confirmed b
                   where i.code=b.code and i.time=b.time""")
    return con.execute("select count(*) from five_confirmed").fetchone()[0]


def load(con, part: Path, day: str, root: Path, overlay: bool, ok_counts=None):
    ok_counts=ok_counts or {}
    con.register('pg_ok_counts',pa.table({'code':pa.array(list(ok_counts),pa.string()),
                                          'pg_ok':pa.array(list(ok_counts.values()),pa.int32())}))
    _input(con,part,day,'1m','raw1')
    pack = part/'packed/1m.parquet'
    native_paths = None
    has_rounding = False
    if pack.is_file():
        # These are verified native prices for charting, not real-time receipts.
        # Keep the individual vendor versions on every overlapping minute.
        with pack.open('rb') as file:
            receipt = json.loads(pq.ParquetFile(file).schema_arrow.metadata[b'pack_receipt'])
        if (receipt['day'] != day or receipt['origin'] != 'netdisk_zip' or receipt['adjustment'] != 'n'
                or datetime.fromisoformat(receipt['observed_at']).tzinfo is None):
            raise ValueError('invalid archive receipt')
        checked=pack.with_name('rechecked.parquet')
        if checked.is_file():
            data=json.loads(pq.ParquetFile(checked).schema_arrow.metadata[b'pack_receipt'])
            if (data['day']!=day or data['origin']!='liangmai_rechecked' or data['adjustment']!='n'
                    or datetime.fromisoformat(data['observed_at']).tzinfo is None):
                raise ValueError('invalid correction receipt')
            _input(con,part,day,'1m','rechecked',[str(checked)])
            con.execute("""insert into raw1 select * from rechecked where code not in
                 (select distinct code from raw1) and code in (select code from rechecked
                  group by code having count(*)=241 and bool_and(source='liangmai_rechecked'))""")
        _input(con, part, day, '1m', 'packed', [str(pack)])
        con.execute("""insert into raw1 select p.* from packed p
                       anti join raw1 using(code,time) where p.source='netdisk_zip'""")
        con.execute("drop table packed")
        fixes=pack.with_name('turnover.parquet')
        if fixes.is_file():
            from app.chart_feed.turnover import receipt
            receipt(pq.ParquetFile(fixes),day)
            con.execute("""create temp table repairs as select b.* from raw1 a join
               read_parquet(?,hive_partitioning=false) b on a.code=b.code and a.time=b.time
               and a.source=b.source and a.open=b.open and a.close=b.close and a.high=b.high and a.low=b.low
               and a.volume_lots is null and a.amount_yuan is null""",[str(fixes)])
            if con.execute("select 1 from repairs group by code,time having count(*)>1 limit 1").fetchone():
                raise ValueError("duplicate turnover repair")
            con.execute("""update raw1 a set volume_lots=b.volume_lots,amount_yuan=b.amount_yuan
                           from repairs b where a.code=b.code and a.time=b.time""")
            con.execute("""create temp table rounded as select code,time,bucket_lots,bucket_yuan
                           from repairs where kind='rounded_lots' and volume_lots is null
                           and reported_lots=0 and amount_yuan>0 and bucket_lots>0 and bucket_yuan>0""")
            has_rounding = True
        complete = {r[0] for r in con.execute("""select code from raw1 group by code
                         having count(*) filter(where substr(time,12,5)<>'09:30')=240""").fetchall()}
        native_paths = [str(p) for p in part.glob('*-5m.parquet') if p.name[:6] not in complete]
    if overlay:
        # After a full-market XMIN repair this can contain 1.3M rows.
        # Do not hold a list of Python dictionaries and its conversion in RAM.
        from app.services.merge_sources import iter_session, stock_symbol
        from itertools import islice
        schema = pa.schema([
            ('code',pa.string()),('time',pa.string()),('open',pa.float64()),
            ('high',pa.float64()),('low',pa.float64()),('close',pa.float64()),
            ('volume_lots',pa.float64()),('amount_yuan',pa.float64()),
            ('source',pa.string()),('auction_included',pa.bool_())])
        def batches():
            rows = iter_session(day,root=root)
            while chunk := list(islice(rows,8192)):
                valid = [dict(r,code=r['symbol'][:6],time=r['ts'],source=r['src'])
                         for r in chunk if r['ts'][:10]==day and r['adjust']=='n'
                         and stock_symbol(r['symbol'][:6])==r['symbol']]
                if valid:
                    yield pa.RecordBatch.from_pylist(valid,schema=schema)
        con.register('updates',pa.RecordBatchReader.from_batches(schema,batches()))
        try:
            # The vendor archive retains precedence over all public fills.
            con.execute("""create temp table new_rows as select u.* from updates u anti join raw1 r using(code,time)""")
        finally:
            con.unregister('updates')
        con.execute('insert into raw1 select * exclude(auction_included) from new_rows')
        con.execute("""delete from raw1 where substr(time,12,5)='09:30' and code in (
            select code from new_rows where substr(time,12,5)='09:31' and auction_included)""")
    _input(con,part,day,'5m','raw5',native_paths)
    if pack.is_file() and native_paths:
        # Partial archive data must not obscure a full native 5m series.
        con.execute('delete from raw1 where code in (select code from raw5 group by code having count(*)=48)')
    # Pick one basis per stock and day. Never mix overlapping 1m and 5m volumes.
    con.execute("""create temp table inputs as
        select *, 1 as width, source in ('liangmai_rechecked','netdisk_zip','本地归档原生1分钟','liangmai','kline_vip_history','kline_history','market_bj_kline','quote_bars_history') as verified, false as bucket_confirmed from raw1
        union all select *, 5 as width, false as verified, false as bucket_confirmed from raw5
        where code not in (select distinct code from raw1)""")
    confirmed = _check_five_lots(con) if has_rounding else 0
    stats=con.execute("""select code,count(*) filter (where verified),
        bool_or(verified and substr(time,12,5)='09:30'), max(width)
        from inputs group by code order by code""").fetchall()
    if not stats:
        raise ValueError(f'{day} 无有效本地分钟线')
    verified=[s for s in stats if s[1]]
    missing=[s[0] for s in verified if not s[2]]
    total=len(verified)
    sources=dict(con.execute('select source,count(*) from inputs group by source').fetchall())
    return dict(symbols_total=total,symbols_with_auction=total-len(missing),
                symbols_missing_auction=len(missing),missing_sample=missing[:50],
                missing_truncated=len(missing)>50,
                coverage_pct=round(100*(total-len(missing))/total,4) if total else None,
                note='原生分钟按实收计。首桶缺竞价时量额可能偏低。'), dict(
                verified_symbols=total, full_1m_symbols=sum(s[1]-int(bool(s[2]))==240 for s in stats),
                confirmed_by_5m=confirmed,
                rechecked_minutes=sources.get('liangmai_rechecked',0),
                archive_minutes=sources.get('netdisk_zip',0)+sources.get('本地归档原生1分钟',0),
                reconstructed_minutes=sources.get('market_tick_bj_history',0),
                native_5m_only=sum(s[3]==5 for s in stats),
                src_youzi=sources.get('youzi',0),src_sina=sources.get('sina',0))


def aggregate(con, day, period, n, schema):
    # End labels, anchored at 09:30 / 13:00. A separate auction point does
    # not count toward the five continuous candles of a complete first bar.
    stmt=f"""
    with minutes as (
        select *,cast(substr(time,12,2) as int)*60+cast(substr(time,15,2) as int) m,
            count(*) filter(where verified) over (partition by code) n_verified
        from inputs
    ), aligned as (
        select *, if(m<=690,570,780) base,
          base+greatest(0,(m-base-1)//{n})*{n} as bucket from minutes
    )
    select code as symbol,
        ? || ' ' || printf('%02d:%02d:00',bucket//60,bucket%60) as ts,
        ? as date, ? as period, arg_min(open,time) as open, max(high) as high,
        min(low) as low, arg_max(close,time) as close,
        sum(volume_lots order by time) as volume, sum(amount_yuan order by time) as amount,
        count(*)::int as bars, sum(if(m>base,width,0))<{n} as partial,
        greatest(min(n_verified),coalesce(max(pg_ok),0))<121 as degraded, string_agg(distinct source,'+' order by source)
            ||if(bool_or(bucket_confirmed) and {n}%5=0,'+native_5m_lots','') as src,
        'n' as adjust, count(*) filter(where volume_lots is null and not (bucket_confirmed and {n}%5=0))>0 as volume_incomplete,
        count(amount_yuan)<>count(*) as amount_incomplete
    from aligned left join pg_ok_counts using(code) group by code,bucket order by code,bucket"""
    return con.sql(stmt,params=[day,day,period]).to_arrow_table().cast(schema)
