"""Read one symbol from a dated unadjusted mainland archive without extracting files."""
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
import io
import logging
import os
from pathlib import Path
import shutil
import subprocess
from zipfile import BadZipFile, ZipFile

from app.liangmai.bar_units import verified_lots
from app.market_hours import time_grid
from app.services.data_evidence import SH
from .models import check_code, check_day
from .validation import finite

DEFAULT_ROOT = '/srv/guanmai/market/stock/A股分钟数据'
UNZIP = shutil.which('unzip')
GRIDS = {1: frozenset(time_grid(1)), 5: frozenset(time_grid(5)), 60: frozenset(('10:30','11:30','14:00','15:00'))}
log = logging.getLogger(__name__)
_disk = ThreadPoolExecutor(max_workers=6, thread_name_prefix='minute-zip')


def _folders(code, interval):
    root = Path(os.environ.get('GUANMAI_MINUTE_ZIP_ROOT', DEFAULT_ROOT))
    market = 'bj' if code.startswith(('4','8','92')) else 'sh' if code.startswith(('6','9')) else 'sz'
    recent, legacy = ('北交所股票', '京市') if market=='bj' else ('沪深股票', '沪深')
    return market+code+'.csv', (root/recent/'每日更新'/f'{interval}分钟',
                                root/f'A股_分时数据_{legacy}'/f'{interval}分钟_按月归档')


def _year_folder(code, interval):
    """Yearly rollup zips cover sessions the dated daily/monthly archives never received.

    They are a last-resort fallback: a dated zip, when present, always wins.
    """
    root = Path(os.environ.get('GUANMAI_MINUTE_ZIP_ROOT', DEFAULT_ROOT))
    market = 'bj' if code.startswith(('4','8','92')) else 'sh' if code.startswith(('6','9')) else 'sz'
    recent = '北交所股票' if market=='bj' else '沪深股票'
    return market, root/recent/f'{interval}分钟_按年汇总'


def _version(path):
    try:
        st = path.stat()
        return st.st_ino, st.st_mtime_ns, st.st_size
    except FileNotFoundError:
        return None


@lru_cache(maxsize=40)
def _months(folder, version):
    return sorted(p.name for p in folder.iterdir() if len(p.name)==7 and p.name[4]=='-')


@lru_cache(maxsize=128)
def _days(month, interval, version):
    return sorted(p.name[:8] for p in month.glob(f'????????_{interval}min.zip') if p.name[:8].isdigit())


@lru_cache(maxsize=64)
def _years(folder, interval, version):
    return sorted(p.name[:4] for p in folder.glob(f'????_{interval}min.zip') if p.name[:4].isdigit())


@lru_cache(maxsize=256)
def _year_days(path, member, version):
    """Distinct session dates present in one yearly member, read once per archive revision."""
    data = _member(path, member)
    if not data:
        return ()
    try:
        source = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        source = data.decode('gb18030')
    days = set()
    for line in source.splitlines()[1:]:
        stamp = line[:19].replace('/','-')
        if len(stamp)>=10 and stamp[4]=='-' and stamp[7]=='-':
            days.add(stamp[:10])
    return tuple(sorted(days))


def latest_day(code, before, interval=1):
    """Latest available *market partition* through the requested day, inclusively."""
    check_code(code)
    check_day(before)
    if interval not in GRIDS:
        raise ValueError('仅支持本地1、5、60分钟档案')
    _, folders = _folders(code, interval)
    found = []
    for folder in folders:
        if not (version := _version(folder)):
            continue
        for m in reversed(_months(folder, version)):
            if m > before[:7]:
                continue
            if found and m.replace('-','') < max(found)[:6]:
                break
            part = folder/m
            days = _days(part, interval, _version(part))
            selected = max((d for d in days if d <= before.replace('-','')), default=None)
            if selected:
                found.append(selected)
                break
    market, year_folder = _year_folder(code, interval)
    if version := _version(year_folder):
        for year in reversed(_years(year_folder, interval, version)):
            if year > before[:4]:
                continue
            path = year_folder/f'{year}_{interval}min.zip'
            yv = _version(path)
            if not yv:
                continue
            ymember = f'{market}{code}_{year}.csv'
            days = _year_days(path, ymember, yv)
            selected = max((d for d in days if d <= before), default=None)
            if selected:
                found.append(selected.replace('-',''))
            break
    if found:
        value = max(found)
        return value[:4]+'-'+value[4:6]+'-'+value[6:]


def _member(path, member):
    # Info-ZIP searches the central directory in native code. The stdlib fallback
    # keeps the same exact-member lookup on Linux installations without unzip.
    if UNZIP:
        # ZIP stores its central directory at EOF. Reading it ahead avoids a
        # separate cold seek from the end marker back to the member index.
        if hasattr(os, 'posix_fadvise'):
            with path.open('rb') as source:
                start = max(0, os.fstat(source.fileno()).st_size - 512*1024)
                try:
                    os.posix_fadvise(source.fileno(), start, 0, os.POSIX_FADV_WILLNEED)
                except OSError:
                    pass  # Filesystems can decline a performance hint.
        found = subprocess.run([UNZIP, '-p', str(path), member], capture_output=True)
        if found.returncode == 11:  # exact member absent
            return None
        if found.returncode:
            raise BadZipFile(f'查询 ZIP 成员失败（{found.returncode}）')
        return found.stdout
    with ZipFile(path) as archive:
        try:
            return archive.read(member)
        except KeyError:
            return None


def _read(path, member, day, interval, version):
    try:
        data = _member(path, member)
        if not data:
            return ()
        try:
            source = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            source = data.decode('gb18030')
        revision = datetime.fromtimestamp(version[1]/1e9, SH).isoformat()
        code = member[:-4].split('_')[0]
        rows = {}
        conflicts = set()
        for r in csv.DictReader(io.StringIO(source)):
            stamp = r.get('时间','').replace('/','-')
            if (stamp[:10]!=day or stamp[11:16] not in GRIDS[interval] or stamp[16:] not in ('',':00')
                    or r.get('代码','').lower()!=code):
                continue
            op,high,low,close = (finite(r.get(k)) for k in ('开盘价','最高价','最低价','收盘价'))
            if None in (op,high,low,close) or not 0 < low <= min(op,close) <= max(op,close) <= high:
                continue
            t = day+' '+stamp[11:16]+':00'
            bar = dict(t=t, o=op, h=high, l=low, c=close, pc=None,
                           v=finite(r.get('成交量')), a=finite(r.get('成交额')),
                           source_api='local_unadjusted_zip', source=f'本地归档原生{interval}分钟',
                           source_fetched_at=revision)
            if t in rows and rows[t] != bar:
                conflicts.add(t)
            rows[t] = bar
        bars = [rows[k] for k in sorted(rows.keys()-conflicts)]
        if not verified_lots(bars):
            for r in bars:
                r.update(v=None, a=None)
        return tuple(bars)
    except (OSError, BadZipFile, UnicodeError, csv.Error) as exc:
        log.warning('分钟归档读取失败 %s/%s (%s)', path.name, member, type(exc).__name__)
        return ()


@lru_cache(maxsize=192)
def _requested(path, member, day, interval, version):
    # Store the future so simultaneous requests normally share a decompression.
    return _disk.submit(_read, path, member, day, interval, version)


def read_bars(code, days, interval):
    check_code(code)
    if interval not in GRIDS:
        raise ValueError('仅支持本地1、5、60分钟档案')
    member, folders = _folders(code, interval)
    market, year_folder = _year_folder(code, interval)
    pending = []
    for day in sorted(set(days)):
        check_day(day)
        name = day.replace('-','')+f'_{interval}min.zip'
        revisions = []
        for folder in folders:
            path = folder / day[:7] / name
            if version := _version(path):
                revisions.append((path, member, day, interval, version))
        if not revisions:
            # Yearly rollup fallback: only sessions with no dated zip at all.
            path = year_folder/f'{day[:4]}_{interval}min.zip'
            if version := _version(path):
                revisions.append((path, f'{market}{code}_{day[:4]}.csv', day, interval, version))
        if revisions:
            pending.append((_requested(*revisions[0]), revisions[1:]))
    rows = []
    for current, alternatives in pending:
        result = current.result()
        for args in alternatives:
            if result:
                break
            result = _requested(*args).result()
        rows.extend(dict(r) for r in result)
    return rows
