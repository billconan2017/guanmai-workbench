"""Dated qfq CSV evidence. Only exchange codes and trading dates are used for the new vintage."""
import csv
import json
from datetime import date
import os
from pathlib import Path


def path_for(code):
    root=Path(os.environ.get('GUANMAI_DAILY_CSV_ROOT','/srv/guanmai/market/stock/A股数据'))
    return root/code/f'{code}_daily_qfq.csv'


def archive_edge(code):
    try:
        with path_for(code).open(encoding='utf-8-sig') as file:
            row=next(csv.DictReader(file))
            if row.get('股票代码','').zfill(6)==code:
                return date.fromisoformat(row['日期']).isoformat()
    except (FileNotFoundError,StopIteration,KeyError,ValueError):
        pass
    return None


def archive_dates(code,end):
    with path_for(code).open(encoding='utf-8-sig') as file:
        dates=set()
        for row in csv.DictReader(file):
            if row.get('股票代码','').zfill(6)!=code:
                raise ValueError('local qfq archive symbol mismatch')
            day=date.fromisoformat(row['日期']).isoformat()
            if day<=end:
                dates.add(day)
        return dates


def plan(db,universe,end):
    old={row[0]:(row[1],row[2]) for row in db.execute("SELECT code,json_extract(payload,'$[0].t'),json_extract(payload,'$[#-1].t') FROM series WHERE adjustment='f'")}
    expanded={}
    without_archive=[]
    for code in sorted(universe):
        start=archive_edge(code)
        if not start:
            without_archive.append(code)
            continue
        primary_start,last=old.get(code,(None,None))
        if start>end:
            continue
        gap=0
        if not primary_start or start<primary_start:
            reason='primary_begins_late' if primary_start else 'no_primary'
        else:
            # An old first timestamp alone does not certify the intervening years.
            # A single-stock payload lookup keeps the scan bounded in memory.
            stored=db.execute('SELECT payload FROM series WHERE code=?',(code,)).fetchone()
            actual={r['t'] for r in json.loads(stored[0])}
            gap=len(archive_dates(code,end)-actual)
            if not gap:
                continue
            reason='historical_dates_missing'
        expanded[code]={'first':start,'primary_first':primary_start,'primary_last':last,
                        'reason':reason,'missing_archive_dates':gap if reason=='historical_dates_missing' else None}
    if universe and len(without_archive)==len(universe):
        raise OSError('daily qfq archive not mounted or unreadable')
    return {'schema_version':2,'end':end,'eligible':expanded,'without_archive':without_archive,'universe':len(universe)}
