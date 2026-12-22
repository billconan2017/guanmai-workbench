"""Sina public realtime batch quotes: one server-driven full-market sweep per minute.

Measured limits (2026-12-15 probe, /tmp/sina_limit_probe.py):
- hq.sinajs.cn requires Referer https://finance.sina.com.cn (403 without).
- One request carries at most ~850 symbols (900 -> HTTP 431). Batches of 800.
- 4 batches/s sustained 20s and 1 batch/s x 15s: all 200, p50 latency 40ms.
- The kline endpoint (quotes.sina.cn getKLineData) tolerates 20-burst + 2/s
  sustained without throttling; datalen<=1970 returns bars, >=2000 empty.

Design invariants (public-quote-fallback-leg skill):
- Vendor evidence always wins: rows carry the vendor's timestamp when it is
  newer; sina only fills codes the vendor snapshot lacks or has gone stale on.
- Only today's exchange-stamped quotes are accepted; missing values stay None.
- One sweep per minute at most; outside the session zero transport.
- Receipts are plain JSON under GUANMAI_STATE, never the vendor warehouse.
"""
import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from app.liangmai.parsing import records, snapshot_records
from app.services.data_evidence import SH, quote_time

HQ_URL = 'https://hq.sinajs.cn/list={codes}'
HEADERS = {'Referer': 'https://finance.sina.com.cn',
           'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36'}
BATCH = 800            # hard server cap is between 850 and 900
MIN_INTERVAL = 60      # one sweep per minute, same discipline as the index leg
STALE_SECONDS = 90     # vendor row older than this gets a public refresh
CODE_RE = re.compile(r'\d{6}')

_state = {'at': None, 'day': None}
_lock = asyncio.Lock()


def _root():
    base = Path(os.environ.get('GUANMAI_STATE', str(Path.home() / '.local/share/guanmai/postgres')))
    return base / 'reference' / 'sina_quotes'


def _symbol(code):
    if code.startswith(('60', '68', '90', '5')):
        return 'sh' + code
    if code.startswith(('00', '30', '20', '15', '16', '18', '39')):
        return 'sz' + code
    if code.startswith(('43', '83', '87', '88', '92')):
        return 'bj' + code
    return None


def parse_line(line, day):
    """One hq_str_ assignment -> row dict, or None when not a today quote.

    Stock layout (33 fields): 0 name, 1 open, 2 prev_close, 3 price, 4 high,
    5 low, 8 volume(shares), 9 amount(yuan), 30 date, 31 time.
    Index layout (34 fields): same head, date/time at 30/31 as well on the
    s_ prefixed form; plain index form keeps 30/31 too. We require >=32 fields.
    """
    if 'hq_str_' not in line or '="' not in line:
        return None
    symbol = line.split('hq_str_')[1].split('=')[0].strip()
    fields = line.split('"')[1].split(',')
    if len(fields) < 32 or not symbol[-6:].isdigit():
        return None
    code = symbol[-6:]
    date, clock = fields[30].strip(), fields[31].strip()
    if date != day or not re.fullmatch(r'\d{2}:\d{2}:\d{2}', clock):
        return None
    stamp = f'{date} {clock}'
    price = _num(fields[3])
    if price is None or price <= 0:
        return None  # suspended / pre-open placeholders stay absent, never zero
    prev = _num(fields[2])
    pct = round((price - prev) / prev * 100, 4) if prev else None
    return {'dm': code, 'mc': fields[0].strip() or None, 'p': price,
            'o': _num(fields[1]), 'high': _num(fields[4]), 'low': _num(fields[5]),
            'pre_close': prev, 'pc': pct, 'v': _num(fields[8]), 'cje': _num(fields[9]),
            't': stamp, '_quote_api': 'sina_hq_batch', '_source': 'sina_public'}


def _num(raw):
    try:
        n = float(raw)
        return n if n == n and abs(n) != float('inf') else None
    except (TypeError, ValueError):
        return None


async def fetch_batch(client, codes):
    """One HTTP batch -> {code: row}; [] transport/parse faults never raise."""
    symbols = [s for s in (_symbol(c) for c in codes) if s]
    if not symbols:
        return {}
    try:
        response = await client.get(HQ_URL.format(codes=','.join(symbols)), headers=HEADERS)
        response.raise_for_status()
        text = response.content.decode('gb18030', 'replace')
    except (httpx.HTTPError, UnicodeError):
        return {}
    day = datetime.now(SH).date().isoformat()
    out = {}
    for line in text.split(';'):
        row = parse_line(line, day)
        if row:
            out[row['dm']] = row
    return out


async def _universe(day):
    """All tradable-prefix codes from today's stock list evidence."""
    from app.chart_feed.market_snapshots import read_evidence
    result = await read_evidence(day, ['basic_stock_list'])
    rows, _stamp = result.get('basic_stock_list', ([], None))
    codes = []
    for r in records(rows):
        code = str(r.get('dm') or r.get('code') or '').split('.')[0]
        if CODE_RE.fullmatch(code) and code.startswith(('00', '30', '60', '68', '43', '83', '87', '88', '92')):
            codes.append(code)
    return sorted(set(codes))


async def _vendor_rows(day):
    from app.chart_feed.market_snapshots import read_evidence
    result = await read_evidence(day, ['market_snapshot_all'])
    rows, _stamp = result.get('market_snapshot_all', ([], None))
    return {r['code']: r for r in snapshot_records(rows)}


def _vendor_fresh(row, now):
    stamp = quote_time(row.get('t'))
    return bool(stamp and stamp.date().isoformat() == now.date().isoformat()
                and (now - stamp).total_seconds() <= STALE_SECONDS)


def _save(day, rows, meta):
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / (day + '.json.tmp')
    tmp.write_text(json.dumps({'day': day, 'meta': meta, 'rows': rows}, ensure_ascii=False),
                   encoding='utf-8')
    tmp.replace(root / (day + '.json'))


def load_receipt(day):
    """Read today's public quote receipt; {} when absent or torn."""
    try:
        data = json.loads((_root() / (day + '.json')).read_text(encoding='utf-8'))
        if data.get('day') == day and isinstance(data.get('rows'), dict):
            return data['rows']
    except (OSError, ValueError):
        pass
    return {}


async def sweep(now=None):
    """One full-market public sweep. Returns added/refreshed row count.

    Only runs in session on a trade day, at most once per MIN_INTERVAL.
    Vendor rows that are fresh today are kept verbatim; sina fills the rest.
    """
    now = now or datetime.now(SH)
    day = now.date().isoformat()
    from app.chart_feed.collector import trading_phase
    from app.services.market_session import session_state, stored_calendar
    if not trading_phase(now) or now.weekday() >= 5:
        return 0
    if session_state(day, await stored_calendar())['state'] != 'open':
        return 0
    if _state['day'] == day and _state['at'] and (now - _state['at']).total_seconds() < MIN_INTERVAL:
        return 0
    async with _lock:
        if _state['day'] == day and _state['at'] and (now - _state['at']).total_seconds() < MIN_INTERVAL:
            return 0
        _state.update(at=now, day=day)
        codes = await _universe(day)
        if not codes:
            return 0
        vendor = await _vendor_rows(day)
        kept = {c: r for c, r in vendor.items() if _vendor_fresh(r, now)}
        targets = [c for c in codes if c not in kept]
        fetched = {}
        async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
            for i in range(0, len(targets), BATCH):
                fetched.update(await fetch_batch(client, targets[i:i + BATCH]))
        rows = {**kept, **fetched}
        if rows:
            await asyncio.to_thread(_save, day, rows, {
                'swept_at': now.isoformat(), 'universe': len(codes),
                'vendor_kept': len(kept), 'sina_rows': len(fetched),
                'batches': (len(targets) + BATCH - 1) // BATCH,
                'source': 'hq.sinajs.cn batch<=800, Referer finance.sina.com.cn'})
        return len(fetched)


def reset():
    """Test hook: drop rate-limit state (receipts stay on disk)."""
    _state.update(at=None, day=None)
