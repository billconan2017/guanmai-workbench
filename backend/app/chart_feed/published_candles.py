"""Display-only 1m inputs shared by period charts and the local trend reader.

No quote dots, counter deltas or additional network requests here. The merge
store contains end-labelled unadjusted minutes and an immutable receipt clock.
"""
from contextlib import closing
from datetime import date
from functools import lru_cache
import json
import logging
import sqlite3

from app.chart_feed import market_minutes
from app.liangmai.bar_units import verified_lots
from app.services import merge_sources
from app.market_hours import time_grid
from app.services.data_evidence import quote_time

log = logging.getLogger(__name__)
_PROVIDERS = {
    'liangmai': {'kline_history', 'kline_vip_history', 'market_bj_kline'},
    'youzi': {'youzi_xmin_1m'},
    'sina': {'sina_kline_1m'},
}
_LABELS = {'youzi_xmin_1m': '柚子', 'sina_kline_1m': '新浪'}


def tail_path(day):
    return merge_sources._path(None).parent/'chart_tail_5m'/f'{date.fromisoformat(day)}.json'


@lru_cache(maxsize=16)
def _reported(path, inode, mtime_ns, size):
    return json.loads(path.read_bytes())


def tail_bars(code, day, now):
    """Chart-only reported interval. Never feed these values into the 1m grid."""
    try:
        path=tail_path(day)
        st=path.stat()
        data=_reported(path,st.st_ino,st.st_mtime_ns,st.st_size)
        return {r['t']:dict(r) for hm,r in data[code].items()
                if r['source_api']=='youzi_xmin_5m' and r['code']==code and r['t'][:10]==day
                and hm in time_grid(5) and r['t'][11:]==hm+':00' and r.get('complete') is True
                and quote_time(r['t'])<=quote_time(r['published_at'])<=now}
    except (OSError,KeyError,ValueError,TypeError,AttributeError):
        return {}


def revision(code, days, now):
    """Invalidate only the requested symbol on late fills, including WAL writes.

    Versions are append-only. Count as well as max so a late, older receipt
    invalidates even when the tail timestamp remains unchanged.
    """
    path = merge_sources._path(None)
    if not path.is_file() or not days:
        return None
    try:
        symbol = merge_sources.stock_symbol(code)
        placeholders = ','.join('?' for _ in days)
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.05)) as db:
            count, stamp = db.execute(f"""SELECT count(*), max(fetched_at) FROM minute_versions
                WHERE day IN ({placeholders}) AND symbol=? AND fetched_at<=?""",
                [*days, symbol, now.isoformat(timespec='microseconds')]).fetchone()
        return [path.stat().st_ino, count, stamp] if count else None
    except (ValueError, OSError, sqlite3.Error):
        return None


def _bars(code, day, now):
    rows = market_minutes.chart_minutes(code,day,now)
    # Use the same exact-OHLC alternate as trend when Liangmai omits size.
    missing = {r['ts']: r for r in rows if r['src']=='liangmai'
               and None in (r['volume_lots'], r['amount_yuan'])}
    if missing:
        for r in merge_sources.read_bars(day, code, as_of=now, source='youzi'):
            prior = missing.get(r['ts'])
            if prior and market_minutes.prefer_published_minute(market_minutes._merged_row(prior), r, now):
                missing[r['ts']] = r
    return [missing.get(r['ts'], r) for r in rows]


def fill(native, code, day, now):
    """Complete a local native grid using the same minute winners as trend."""
    try:
        rows = _bars(code, day, now)
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        log.warning('分钟合并仓暂不可用 %s %s %s', code, day, type(exc).__name__)
        return
    for r in rows:
        ts = r['ts']
        if (ts[:10] != day or r['code'] != code or r['adjust'] != 'n'
                or r['quality'] not in ('ok', 'backfill')
                or r['source'] not in _PROVIDERS.get(r['src'], ())
                or not quote_time(ts) <= quote_time(r['fetched_at']) <= now):
            continue
        hm = ts[11:16]
        row = dict(t=ts, o=r['open'], h=r['high'], l=r['low'], c=r['close'], pc=None,
                   v=r['volume_lots'], a=r['amount_yuan'], volume_basis='native_lots',
                   source_api=r['source'], published_at=r['fetched_at'],
                   auction_included=r['auction_included'])
        # Genuine zero-trade bars are valid. Do not infer turnover, substitute
        # another source's volume or convert an unknown quantity to zero.
        if (row['v'], row['a']) != (0, 0) and not verified_lots([row]):
            row.update(v=None, a=None)
        prior = native.get(hm)
        if prior:
            if (None not in (prior['v'],prior['a']) or row['v'] is None
                    or any(prior[k] != row[k] for k in ('o','h','l','c'))):
                continue
            row['pc'] = prior['pc']
        native[hm] = row


def provenance(parts):
    providers = {_LABELS.get(p['source_api'], '本地原生') for p in parts}
    name = next(iter(providers)) if len(providers) == 1 else '多源'
    return dict(source=name+'1分钟合成', published_at=max(p['published_at'] for p in parts if p.get('published_at')),
                auction_included=any(p.get('auction_included') for p in parts))
