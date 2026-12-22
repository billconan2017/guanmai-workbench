"""Listing-date evidence from the dated, exchange-qualified local stock master."""
import csv
import json
from datetime import date
from functools import lru_cache
import os
from pathlib import Path


def listing_file():
    return Path(os.getenv('GUANMAI_LISTING_CSV','/srv/guanmai/market/A股数据_zip/股票列表.csv'))


@lru_cache(maxsize=4)
def _load(path, identity):
    dates={}
    conflicts=set()
    exchanges={'SSE':'SH','SZSE':'SZ','BSE':'BJ'}
    with path.open(encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            code=row.get('股票代码','')
            suffix=exchanges.get(row.get('交易所代码'))
            if len(code)!=6 or not code.isascii() or not code.isdigit() or not suffix or row.get('TS代码')!=f'{code}.{suffix}':
                continue
            value=row.get('上市日期','')
            if len(value)!=8 or not value.isascii() or not value.isdigit():
                continue
            try:
                listed=date.fromisoformat(f'{value[:4]}-{value[4:6]}-{value[6:]}').isoformat()
            except ValueError:
                continue
            if code in dates and dates[code]!=listed:
                conflicts.add(code)
            dates[code]=listed
    return {c:d for c,d in dates.items() if c not in conflicts}


def ipo_file():
    from app.services import daily_warehouse
    return Path(os.getenv('GUANMAI_IPO_STORE', daily_warehouse.ROOT/'history_repair/ipo-listings.json'))


@lru_cache(maxsize=4)
def _ipo(path, identity):
    payload=json.loads(path.read_bytes())
    return payload if payload.get('source')=='basic_ipo_calendar' else {}


def _read(path, load):
    try:
        stat=path.stat()
        return load(path,(stat.st_ino,stat.st_size,stat.st_mtime_ns))
    except (OSError,UnicodeError,ValueError,csv.Error):
        return {}


def listing_evidence(code):
    stock_master=_read(listing_file(),_load).get(code)
    calendar=_read(ipo_file(),_ipo).get('dates',{}).get(code)
    if calendar and stock_master and calendar!=stock_master:
        return None,None
    if stock_master:
        return stock_master,'local_exchange_stock_master'
    return (calendar,'basic_ipo_calendar') if calendar else (None,None)


def listed_at(code):
    return listing_evidence(code)[0]


def ipo_updated_on():
    return _read(ipo_file(),_ipo).get('checked_at','')[:10]


def save_ipo_dates(rows, at):
    from app.services.history_repair import atomic_file
    dates={}
    conflicts=set()
    for row in rows:
        code=str(row.get('zqdm') or '')
        if len(code)!=6 or not code.isascii() or not code.isdigit():
            continue
        try:
            listing=date.fromisoformat(str(row['ssrq'])).isoformat()
            subscribed=date.fromisoformat(str(row['sgrq'])).isoformat()
        except (KeyError,ValueError,TypeError):
            continue
        if not subscribed<=listing<=at[:10]:
            continue
        if code in dates and dates[code]!=listing:
            conflicts.add(code)
        dates[code]=listing
    for code in conflicts:
        dates.pop(code)
    if not dates:
        return False
    with atomic_file(ipo_file()) as tmp:
        tmp.write_text(json.dumps(dict(source='basic_ipo_calendar',field='ssrq',checked_at=at,dates=dates)))
    return True
