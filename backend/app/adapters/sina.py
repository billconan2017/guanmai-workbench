"""1m source transport and exchange-time normalization."""
import json
import re
from datetime import datetime, timedelta

import httpx
from math import isfinite
from app.services.data_evidence import SH, quote_time

KLINE_URL = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData'
             '?symbol={symbol}&scale=1&ma=no&datalen={datalen}')
HEADERS = {'Referer': 'https://finance.sina.com.cn',
           'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36'}
SOURCE_API = 'sina_kline_1m'
BATCH_ID = 'sina1m'
DATALEN = 250

def _symbol(code):
    from app.chart_feed.sina_realtime import _symbol as sym
    return sym(code)


def parse_bars(text_body, code, day, now):
    """JSONP body -> completed, validated minute rows with exchange end labels.

    Starting labels publish at L+1. Close-labelled sessions publish at
    their actual close. Both use a conservative one-minute settle guard.
    """
    match = re.search(r'\((\[.*\])\)', text_body, re.S)
    if not match:
        return []
    try:
        bars = json.loads(match.group(1))
    except ValueError:
        return []
    if not isinstance(bars, list):
        return []
    # Some full sessions begin at 09:31 and have no 09:30 label (e.g.
    # 000837, 2026-12-18). Shifting that series a second time duplicates
    # the opening auction at 09:32. Explicit 09:30/13:00 are left labels.
    # The complete market-day request spans 250 rows, never a short tail.
    labels = {str(r.get('day'))[11:16] for r in bars if isinstance(r, dict)
              and str(r.get('day','')).startswith(day)}
    right = not labels.intersection({'09:30','13:00'}) and bool(
        labels.intersection({'09:31','11:30','15:00'}))
    out = []
    for raw in bars:
        if not isinstance(raw, dict) or not str(raw.get('day', '')).startswith(day):
            continue
        stamp = quote_time(raw.get('day'))
        if stamp is None or stamp.second or stamp.microsecond:
            continue
        end = stamp if right else stamp + timedelta(minutes=1)
        # Keep the original one-minute settle guard even on ambiguous
        # right-labelled series. Never move a growing candle into the past.
        if stamp + timedelta(minutes=1) > now:
            continue
        hm = end.strftime('%H:%M')
        if end > now or not ('09:31' <= hm <= '11:30' or '13:01' <= hm <= '15:00'):
            continue
        try:
            o, h, l, c = (float(raw[k]) for k in ('open', 'high', 'low', 'close'))
            shares, amount = float(raw.get('volume') or 0), float(raw.get('amount') or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(isfinite(x) for x in (o,h,l,c,shares,amount)):
            continue
        if not (o > 0 and 0 < l <= min(o, c) <= max(o, c) <= h) or shares < 0 or amount < 0:
            continue
        if (shares == 0) != (amount == 0):
            shares = amount = 0.0
        out.append(dict(src='sina', fetched_at=now.isoformat(), auction_included=hm == '09:31',
                        minute=end.isoformat(), open=o, high=h, low=l, price=c,
                        volume=shares / 100.0, amount=amount, source_at=end.isoformat()))
    return out


async def fetch_minutes(client, code, day, now, datalen=DATALEN):
    symbol = _symbol(code)
    if not symbol:
        return []
    try:
        response = await client.get(KLINE_URL.format(symbol=symbol, datalen=datalen), headers=HEADERS)
        response.raise_for_status()
        body = response.content.decode('utf-8', 'replace')
    except (httpx.HTTPError, UnicodeError):
        return []
    return parse_bars(body, code, day, datetime.now(SH))
