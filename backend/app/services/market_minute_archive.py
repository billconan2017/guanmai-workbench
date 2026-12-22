"""Retain T and T-1 in SQL. Archive older sessions atomically without pruning existing long history."""
import asyncio
from datetime import date
import filecmp
import logging
import os
from pathlib import Path
import tempfile
import time

from sqlalchemy import text
from app.database import engine
from app.services.market_minute_store import DAY_LOCK, _note_failure
from app.services.market_session import stored_calendar

log = logging.getLogger(__name__)
COLUMNS = ('trade_date','minute','code','open','high','low','price','prev_close','pct',
           'volume','amount','source_at','batch_id','quality','first_source_at','first_seen_at','observed_at')


def archive_path(day: date):
    root = Path(os.environ.get('GUANMAI_MARKET_MINUTE_ROOT',
                               Path.home()/'.local/share/guanmai/warehouse/minutes_market'))
    return root / day.isoformat() / 'minute.parquet'


def retention_cutoff(calendar, day, sessions_to_keep=60):
    sessions = sorted({d for d in calendar if d <= day and date.fromisoformat(d).weekday() < 5})
    return date.fromisoformat(sessions[-sessions_to_keep]) if len(sessions) >= sessions_to_keep else None


def archive_schema():
    import pyarrow as pa
    stamp = pa.timestamp('us',tz='Asia/Shanghai')
    types = {'trade_date':pa.date32(), 'minute':stamp, 'code':pa.string(),
             'source_at':stamp, 'first_seen_at':stamp, 'observed_at':stamp,
             'first_source_at':stamp, 'batch_id':pa.string(), 'quality':pa.string()}
    return pa.schema([(col,types.get(col,pa.decimal128(32,8))) for col in COLUMNS],
                     metadata={b'dataset':b'wb_market_minute',b'version':b'1'})


CAL_COLUMNS = ('trade_date','code','minute','observed_at','open','high','low','price',
               'volume_native','volume_lots','amount','source_api','quality','evidence_id')


def calibrated_path(day):
    return archive_path(day).parents[1]/'calibrated'/day.isoformat()/'minute.parquet'


def calibrated_schema():
    import pyarrow as pa
    stamp=pa.timestamp('us',tz='Asia/Shanghai')
    types={'trade_date':pa.date32(),'code':pa.string(),'minute':stamp,'observed_at':stamp,
           'source_api':pa.string(),'quality':pa.string(),'evidence_id':pa.int64()}
    return pa.schema([(k,types.get(k,pa.decimal128(32,8))) for k in CAL_COLUMNS],
                     metadata={b'dataset':b'wb_market_minute_calibration',b'version':b'1'})


def read_calibrated(path,codes,asof):
    from app.datahub.parquet_query import _rows
    import pyarrow.parquet as pq
    if not pq.read_schema(path).equals(calibrated_schema(),check_metadata=True):
        raise ValueError('Unknown calibration archive schema')
    return _rows([path],"""code=ANY(?) AND minute<=? AND observed_at<=?
                    QUALIFY row_number() OVER (PARTITION BY code,minute ORDER BY observed_at DESC)=1""",
                 [list(codes),asof,asof],"code,minute")


def _open_archive(path, is_calibrated=False):
    import pyarrow.parquet as pq
    schema = calibrated_schema() if is_calibrated else archive_schema()
    path.parent.mkdir(parents=True,exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.minute-', suffix='.tmp')
    os.close(fd)
    try:
        return Path(temp), pq.ParquetWriter(temp,schema,compression='zstd'), schema
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _write_rows(writer,schema,rows):
    import pyarrow as pa
    writer.write_table(pa.Table.from_pylist([dict(row) for row in rows], schema=schema))


def _publish(temp,path,count):
    import pyarrow.parquet as pq
    if pq.read_metadata(temp).num_rows != count:
        raise RuntimeError('parquet row count mismatch')
    with temp.open('rb') as f:
        os.fsync(f.fileno())
    # Publish atomically without clobbering another warehouse. If a previous
    # process died after publish but before SQL commit, the same bytes are safe.
    try:
        os.link(temp,path)
    except FileExistsError:
        if not filecmp.cmp(temp,path,shallow=False):
            raise RuntimeError('conflicting day partition; kept SQL and existing parquet')
    directory = os.open(path.parent,os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


async def archive_day(day, *, calibrated=False):
    path = calibrated_path(day) if calibrated else archive_path(day)
    table = 'wb_market_minute_calibration' if calibrated else 'wb_market_minute'
    columns = CAL_COLUMNS if calibrated else COLUMNS
    async with engine.begin() as conn:
        await conn.execute(DAY_LOCK, {'lock_day':int(day.strftime('%Y%m%d'))})
        query = 'SELECT '+','.join(columns)+' FROM '+table+' WHERE trade_date=:day ORDER BY minute,code,observed_at'
        count = 0
        temp = writer = None
        try:
            async with conn.stream(text(query),{'day':day}) as stream:
                async for rows in stream.mappings().partitions(8192):
                    if temp is None:
                        temp,writer,schema = await asyncio.to_thread(_open_archive,path,calibrated)
                    await asyncio.to_thread(_write_rows,writer,schema,rows)
                    count += len(rows)
            if not count:
                return 0
            await asyncio.to_thread(writer.close)
            writer = None
            await asyncio.to_thread(_publish,temp,path,count)
            deleted = await conn.execute(text('DELETE FROM '+table+' WHERE trade_date=:day'),{'day':day})
            if deleted.rowcount != count:
                raise RuntimeError('SQL day changed during archive')
            await conn.execute(text("DELETE FROM data_gaps WHERE dataset='market_minute_archive' AND key=:key"),
                               {'key':day.isoformat()})
        finally:
            if writer is not None:
                await asyncio.to_thread(writer.close)
            if temp is not None:
                temp.unlink(missing_ok=True)
    log.info('Archived market minutes: day=%s rows=%d',day,count)
    return count


async def archive_expired(day):
    cutoff = retention_cutoff(await stored_calendar(),day,sessions_to_keep=2)
    if cutoff is None:
        return False
    async with engine.connect() as conn:
        expired = (await conn.execute(text("""SELECT trade_date FROM wb_market_minute WHERE trade_date < :cutoff
                        UNION SELECT trade_date FROM wb_market_minute_calibration WHERE trade_date < :cutoff ORDER BY trade_date"""),{'cutoff':cutoff})).scalars().all()
    all_ok = True
    for old in expired:
        try:
            await archive_day(old)
            await archive_day(old,calibrated=True)
        except Exception as exc:
            all_ok = False
            await _note_failure('market_minute_archive',old.isoformat(),
                                f'分钟归档失败 ({type(exc).__name__})；保留库内记录')
    return all_ok


_task = None
_last_day = None
_retry = 0.0


def trigger(day):
    global _task
    if _last_day == day or time.monotonic() < _retry or (_task is not None and not _task.done()):
        return
    _task = asyncio.create_task(_run(day),name='market-minute-retention')


async def _run(day):
    global _last_day,_retry
    try:
        if await archive_expired(day):
            _last_day = day
    except Exception as error:
        await _note_failure('market_minute_archive',day,f'保留期检查失败 ({type(error).__name__})')
    finally:
        _retry = time.monotonic() + 900


async def stop():
    if _task is not None and not _task.done():
        await _task
