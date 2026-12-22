"""Retrospective intraday comparisons. No calls to gateways or trading code."""
import asyncio
import json
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from statistics import median

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import text

from app.chart_feed.cache import ttl_singleflight
from app.liangmai.parsing import number
from app.services.data_evidence import SH, quote_time
from app.services.sector_evolution import _sessions, engine, stored_calendar

INDEX_DIR = Path.home() / '.local/share/guanmai/warehouse/index_bars'


def _benchmark(code):
    if code.startswith('30'):
        return '399006', '创业板指'
    if code.startswith('00'):
        return '399001', '深证成指'
    if code.startswith(('60', '68')):
        return '000001', '上证指数'
    return None, None


def _index(symbol, name, day, prior):
    if not symbol or not prior:
        return None
    def prices(d, freq):
        path = INDEX_DIR / ('date=' + d) / f'{symbol}-{freq}.parquet'
        if not path.is_file():
            return []
        rows = pq.ParquetFile(path).read().to_pylist()
        return [r for r in rows if r.get('date') == d and r.get('code') == symbol
                and r.get('source') in ('idx_bars_history','index_bars_history') and r.get('frequency') == freq
                and (number(r.get('close')) or 0) > 0 and str(r.get('time')).startswith(d + ' ')]
    try:
        prev = prices(prior, '1d')
        if len(prev) != 1:
            return None
        base = float(prev[0]['close'])
        if not isfinite(base):
            return None
        now = datetime.now(SH)
        by_minute = {}
        for row in prices(day, '5m'):
            at = row['time'][11:16]
            if not ('09:35' <= at <= '11:30' or '13:05' <= at <= '15:00'):
                continue
            if not at[3:].isdigit() or int(at[3:]) >= 60 or int(at[3:]) % 5 or day+' '+at > now.strftime('%Y-%m-%d %H:%M'):
                continue
            price = float(row['close'])
            if not isfinite(price) or by_minute.get(at, price) != price:
                return None
            by_minute[at] = price
        points = {at:round((by_minute[at] / base - 1) * 100, 4) for at in sorted(by_minute)}
    except (pa.ArrowInvalid, OSError, TypeError, ValueError):
        return None
    return dict(code=symbol, name=name, source='idx_bars_history', prior=prior, points=points,
                raw=dict(by_minute), day=day, at=max(points), last=by_minute[max(points)]) if points else None


def _prev_close(symbol, prior):
    path = INDEX_DIR / ('date=' + prior) / f'{symbol}-1d.parquet'
    if not path.is_file():
        return None
    try:
        rows = pq.ParquetFile(path).read().to_pylist()
    except (pa.ArrowInvalid, OSError):
        return None
    closes = [number(r.get('close')) for r in rows
              if r.get('date') == prior and r.get('code') == symbol
              and r.get('source') in ('idx_bars_history','index_bars_history') and r.get('frequency') == '1d']
    closes = [c for c in closes if c is not None and c > 0]
    return float(closes[0]) if len(closes) == 1 else None


_fives_state = {}  # day -> {'done': set(symbols), 'attempt': monotonic seconds}
_fives_lock = asyncio.Lock()


def _warehouse_fives(symbol, day, now):
    """Native session-end 5m closes already in the warehouse for this day."""
    path = INDEX_DIR / ('date=' + day) / f'{symbol}-5m.parquet'
    if not path.is_file():
        return {}
    try:
        rows = pq.ParquetFile(path).read().to_pylist()
    except (pa.ArrowInvalid, OSError):
        return {}
    out = {}
    conflicts = set()
    for row in rows:
        at = str(row.get('time'))
        if (row.get('date') != day or row.get('code') != symbol
                or row.get('source') not in ('idx_bars_history','index_bars_history') or row.get('frequency') != '5m'
                or not at.startswith(day + ' ')):
            continue
        hm = at[11:16]
        if not ('09:35' <= hm <= '11:30' or '13:05' <= hm <= '15:00'):
            continue
        if not hm[3:].isdigit() or int(hm[3:]) >= 60 or int(hm[3:]) % 5 or at[:16] > now:
            continue
        price = number(row.get('close'))
        if price is None or not isfinite(price) or price <= 0:
            continue
        if hm in out and out[hm] != price:
            out.pop(hm, None)
            conflicts.add(hm)  # conflicting closes are never evidence
            continue
        if hm not in conflicts:
            out[hm] = price
    return out


def _five_rows_validated(raw, symbol, day, now):
    """One native 5m segment, same honesty rules as the minute tape: dated,
    session-end grid, positive OHLC, no future bar, no conflicting duplicates."""
    from app.liangmai.parsing import records
    out = {}
    conflicts = set()
    for row in records(raw):
        stamp = quote_time(row.get('t'))
        if stamp is None or stamp.date().isoformat() != day or stamp.second or stamp.microsecond:
            continue
        hm = stamp.strftime('%H:%M')
        if not ('09:35' <= hm <= '11:30' or '13:05' <= hm <= '15:00'):
            continue
        if int(hm[3:]) % 5 or stamp.strftime('%Y-%m-%d %H:%M') > now:
            continue
        o, h, l, c, v, a = (number(row.get(k)) for k in ('o', 'h', 'l', 'c', 'v', 'a'))
        if None in (o, h, l, c, v) or not 0 < l <= min(o, c) <= max(o, c) <= h or v < 0 or (a is not None and a < 0):
            continue
        if number(row.get('sf', 0)) != 0:
            continue
        pc = number(row.get('pc'))
        # Index volume units are not lot-verified upstream; the warehouse keeps
        # them null (same as the evening import). Turnover stays as published.
        entry = dict(code=symbol, date=day, time=stamp.strftime('%Y-%m-%d %H:%M:%S'),
                     frequency='5m', source='idx_bars_history',
                     open=o, high=h, low=l, close=c,
                     previous_close=pc if pc is not None and pc > 0 else None,
                     volume_lots=None, amount_yuan=a)
        if hm in out and out[hm] != entry:
            out.pop(hm, None)
            conflicts.add(hm)
            continue
        if hm not in conflicts:
            out[hm] = entry
    return out


async def ensure_index_fives(day):
    """The evening import owns the warehouse, but the overview must not wait
    for it: fetch today's native 5m baseline on demand, once per symbol, and
    store it through the same ParquetStore so the import upserts over it.
    In-session a partial day is refetched after a cooldown so the curve keeps
    extending; a complete 48-bar day settles until the evening import.
    Only the three indices with the audited native 5m endpoint; BJ50 has none."""
    from app.services import workbench as wb
    calendar = await stored_calendar()
    if day not in calendar:
        return
    state = _fives_state.setdefault(day, {'done': set(), 'attempt': 0.0})
    now = datetime.now(SH)
    clock = now.strftime('%Y-%m-%d %H:%M')
    symbols = [full[:6] for full, _ in LIVE_INDICES if not full.endswith('.BJ')]
    pending = []
    for symbol in symbols:
        if symbol in state['done']:
            continue
        have = await asyncio.to_thread(_warehouse_fives, symbol, day, clock)
        if len(have) >= 48:
            state['done'].add(symbol)
        else:
            pending.append(symbol)
    if not pending:
        return
    # One transport attempt per day-window; failures cool down, never hammer.
    if datetime.now(SH).timestamp() - state['attempt'] < 120:
        return
    async with _fives_lock:
        if datetime.now(SH).timestamp() - state['attempt'] < 120:
            return
        state['attempt'] = datetime.now(SH).timestamp()
        from app.chart_feed.models import BarBatch
        from app.chart_feed.store import ParquetStore
        store = ParquetStore(INDEX_DIR)
        base = day.replace('-', '')
        for symbol in pending:
            full = next(f for f, _ in LIVE_INDICES if f.startswith(symbol))
            try:
                response = await wb.liangmai.chart_request(
                    'idx_bars_history',
                    dict(index_full=full, interval='5', st=base + '093000', et=base + '150000', lt=48),
                    timeout=35, on_attempt=lambda: None, priority='calibration')
            except Exception:
                continue
            if not response.get('ok'):
                continue
            rows = _five_rows_validated(response.get('data'), symbol, day,
                                       datetime.now(SH).strftime('%Y-%m-%d %H:%M'))
            if not rows:
                continue
            received = datetime.now(SH)
            series = [rows[hm] for hm in sorted(rows)]
            try:
                await asyncio.to_thread(store.upsert, BarBatch(symbol, '5m', series,
                                                               {'observed_at': received.isoformat()}))
            except (OSError, ValueError):
                continue
            have = await asyncio.to_thread(_warehouse_fives, symbol, day,
                                           received.strftime('%Y-%m-%d %H:%M'))
            if len(have) >= 48:
                state['done'].add(symbol)


@ttl_singleflight(seconds=45, maxsize=5)
async def index_strip(day: str):
    """Use the exact prior exchange session. Never substitute equity 000001."""
    calendar = await stored_calendar()
    if day not in calendar:
        return []
    prior = max((d for d in calendar if d < day), default=None)
    indices = [('000001', '上证指数'), ('399001', '深证成指'),
               ('399006', '创业板指'), ('899050', '北证50')]
    rows = await asyncio.gather(*(asyncio.to_thread(_index, code, name, day, prior)
                                  for code, name in indices))
    return [r for r in rows if r]


LIVE_INDICES = [('000001.SH', '上证指数'), ('399001.SZ', '深证成指'),
                ('399006.SZ', '创业板指'), ('899050.BJ', '北证50')]
LIVE_DIR = Path.home() / '.local/share/guanmai/health/index-live'
_live_points = {}  # symbol -> {day, points{HH:MM: last price}}; receipt order kept
_live_lock = asyncio.Lock()
_live_day = None
_live_minute = None
_live_loaded = set()
# Public fallback leg: the vendor's native index 1m history is upstream-500
# (verified 2026-12-14), so completed session minutes may be backfilled from
# Sina's public 1m bars. Cross-checked against the vendor 5m closes at 47/48
# boundaries the same day. Vendor realtime receipts always win; these points
# never enter the native warehouse and are labelled in the strip source.
_SINA_SYMBOLS = {'000001': 'sh000001', '399001': 'sz399001',
                 '399006': 'sz399006', '899050': 'bj899050'}
_sina_state = {}  # day -> {at: datetime, complete: bool}; one fetch per minute max
_SINA_URL = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData'
             '?symbol={symbol}&scale=1&ma=no&datalen={datalen}')
# Sina labels bars by the minute they cover (right labels): the 09:35 bar's
# close equals the vendor 5m 09:35 close at 47/48 boundaries (2026-12-14
# audit). Its grid omits 09:30 and 14:59 and labels the closing auction 15:00.
_SINA_GRID = ([f'09:{m:02d}' for m in range(31, 60)]
              + [f'{h:02d}:{m:02d}' for h in (10, 11) for m in range(60)
                 if not (h == 11 and m > 30)]
              + [f'13:{m:02d}' for m in range(1, 60)]
              + [f'14:{m:02d}' for m in range(60) if m != 59] + ['15:00'])


async def _sina_index_minutes(symbol, datalen=250):
    """Completed public 1m bars for one index; [] on any transport/parse fault."""
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = await client.get(_SINA_URL.format(symbol=symbol, datalen=datalen), headers={
                'Referer': 'https://finance.sina.com.cn', 'User-Agent': 'Mozilla/5.0'})
            response.raise_for_status()
            match = re.search(r'\((\[.*\])\)', response.text, re.S)
            rows = json.loads(match.group(1)) if match else []
    except (httpx.HTTPError, ValueError, UnicodeError):
        return []
    return rows if isinstance(rows, list) else []


async def sina_index_backfill(day):
    """Fill session-minute holes from the public leg without touching receipts.

    Sina bars carry right labels (audited against vendor 5m closes), so a bar
    keeps its own minute. Only minutes already completed at the local clock
    are accepted, only into holes (vendor points always win), and the result
    persists through the same receipt file with a source marker.
    """
    now = datetime.now(SH)
    if day != now.date().isoformat() or now.weekday() >= 5:
        return 0
    state = _sina_state.get(day)
    if state and (state.get('complete') or (now - state['at']).total_seconds() < 60):
        return 0
    _sina_state[day] = dict(at=now, complete=False)
    _live_load(day)
    floor = (now - timedelta(seconds=5)).strftime('%H:%M')
    added = 0
    async with _live_lock:
        for symbol, sina_symbol in _SINA_SYMBOLS.items():
            rows = await _sina_index_minutes(sina_symbol)
            entry = _live_points.get(symbol)
            if entry is None or entry['day'] != day:
                entry = _live_points[symbol] = dict(day=day, points={})
            for row in rows:
                if not isinstance(row, dict) or not str(row.get('day', '')).startswith(day):
                    continue
                stamp = quote_time(row.get('day'))
                close = number(row.get('close'))
                if stamp is None or close is None or close <= 0:
                    continue
                hm = stamp.strftime('%H:%M')
                if hm not in _SINA_GRID or hm > floor:
                    continue
                if hm not in entry['points']:
                    entry['points'][hm] = float(close)
                    added += 1
        if added:
            await asyncio.to_thread(_live_save, day)
        # A full afternoon-closed tape needs no further public transport today.
        if floor >= '15:00' and all(
                len((_live_points.get(s) or {}).get('points', {})) >= len(_SINA_GRID)
                for s in _SINA_SYMBOLS):
            _sina_state[day]['complete'] = True
    return added


async def sina_index_base(symbol, prior):
    """Prior-session close for an index the vendor has no native data for (BJ50).

    Reads the public daily bars and returns the exact prior close, or None.
    Never substitutes a neighbouring day.
    """
    sina_symbol = _SINA_SYMBOLS.get(symbol)
    if not sina_symbol or not prior:
        return None
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = await client.get(_SINA_URL.format(symbol=sina_symbol, datalen=10)
                                        .replace('scale=1', 'scale=240'), headers={
                'Referer': 'https://finance.sina.com.cn', 'User-Agent': 'Mozilla/5.0'})
            response.raise_for_status()
            match = re.search(r'\((\[.*\])\)', response.text, re.S)
            rows = json.loads(match.group(1)) if match else []
    except (httpx.HTTPError, ValueError, UnicodeError):
        return None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and str(row.get('day', '')).startswith(prior):
            close = number(row.get('close'))
            if close is not None and close > 0:
                return float(close)
    return None


def _live_file(day):
    return LIVE_DIR / (day + '.json')


def _live_load(day):
    """Receipts survive a restart; nothing is interpolated across the gap."""
    if day in _live_loaded:
        return
    _live_loaded.add(day)
    try:
        saved = json.loads(_live_file(day).read_bytes())
    except (OSError, ValueError):
        return
    if not isinstance(saved, dict):
        return
    for symbol, points in saved.items():
        if isinstance(points, dict) and points and all(
                isinstance(hm, str) and number(p) is not None and p > 0
                for hm, p in points.items()):
            _live_points[symbol] = dict(day=day, points=dict(points))


def _live_save(day):
    payload = {s: e['points'] for s, e in _live_points.items() if e['day'] == day}
    if not payload:
        return
    try:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _live_file(day).with_suffix('.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False))
        tmp.replace(_live_file(day))
    except OSError:
        pass  # the in-memory tape keeps serving even when the disk is full


def _live_tick(symbol, day, response):
    """One accepted realtime quote becomes one minute point. No interpolation."""
    meta = response.get('_meta') or {}
    if not response.get('ok') or meta.get('dataMissing'):
        return
    row = response.get('data')
    if isinstance(row, list):
        row = row[0] if row else None
    if not isinstance(row, dict):
        return
    price = number(row.get('p'))
    stamp = quote_time(row.get('t'))
    if price is None or price <= 0 or stamp is None or stamp.date().isoformat() != day:
        return
    hm = stamp.strftime('%H:%M')
    if not ('09:30' <= hm <= '11:30' or '13:00' <= hm <= '15:00'):
        return
    # The vendor clock can run a few seconds ahead; never date a point in the future.
    if stamp > datetime.now(SH) + timedelta(seconds=30):
        return
    entry = _live_points.get(symbol)
    if entry is None or entry['day'] != day:
        entry = _live_points[symbol] = dict(day=day, points={})
    # A regressing source minute must not rewrite an accepted point.
    if entry['points'] and hm < max(entry['points']):
        return
    entry['points'][hm] = float(price)


@ttl_singleflight(seconds=45, maxsize=5, cache_if=bool,
                  clock=lambda: datetime.now(SH).timestamp())
async def live_index_points(day):
    """Minute tape for the overview. One batch of realtime quotes per minute,
    shared by every viewer through the same single-flight cache. Outside the
    session this only serves the already collected points: no vendor transport.
    The public Sina leg may still fill completed-minute holes after close."""
    global _live_day, _live_minute
    from app.services import workbench as wb
    _live_load(day)
    now = datetime.now(SH)
    hm = now.strftime('%H:%M')
    active = (day == now.date().isoformat() and now.weekday() < 5
              and ('09:30' <= hm <= '11:30' or '13:00' <= hm <= '15:00'))
    if not active:
        # After the close the vendor tape is frozen, but a day interrupted
        # mid-session still owes its completed minutes to the public leg.
        await sina_index_backfill(day)
    if active and _live_day is None and all(
            hm in _live_points.get(full[:6], {}).get('points', {})
            and _live_points[full[:6]]['day'] == day for full, _ in LIVE_INDICES):
        # A restart inside the same minute: the persisted receipts already
        # cover this minute, so no fresh batch is owed.
        _live_day, _live_minute = day, hm
    if active and (_live_day, _live_minute) != (day, hm):
        async with _live_lock:
            if (_live_day, _live_minute) != (day, hm):
                _live_day, _live_minute = day, hm
                changed = False
                for full, _name in LIVE_INDICES:
                    bj = full.endswith('.BJ')
                    api = 'idx_bj_realtime' if bj else 'idx_realtime'
                    # The BJ endpoint rejects the .BJ suffix (upstream 404 in
                    # an ok envelope); the audited bare code is the real key.
                    code = full[:6] if bj else full
                    try:
                        response = await wb.liangmai.call(api, {'index_code': code}, ttl=0)
                    except Exception:
                        continue  # one bad index never blanks the other tiles
                    before = dict(_live_points.get(full[:6], {}).get('points', {}))
                    _live_tick(full[:6], day, response)
                    changed |= before != _live_points.get(full[:6], {}).get('points', {})
                if changed:
                    await asyncio.to_thread(_live_save, day)
    return {symbol: dict(entry['points']) for symbol, entry in _live_points.items()
            if entry['day'] == day and entry['points']}


_STRIP_TTL = 20.0
_strip_cache = {}
_strip_refreshing = set()


async def _index_strip_compute(day: str):
    """Warehouse 5m bars stay the retrospective base; today's live minute
    points extend the same tile without waiting for the evening import."""
    await ensure_index_fives(day)
    rows, live = await asyncio.gather(index_strip(day), live_index_points(day))
    merged = {r['code']: r for r in rows}
    calendar = await stored_calendar()
    prior = max((d for d in calendar if d < day), default=None) if day in calendar else None
    for full, name in LIVE_INDICES:
        symbol = full[:6]
        points = live.get(symbol)
        if not points:
            continue
        base = None
        if prior:
            base = await asyncio.to_thread(_prev_close, symbol, prior)
        if (base is None or not isfinite(base) or base <= 0) and full.endswith('.BJ'):
            # The vendor publishes no native BJ50 history; the public daily
            # close is the only prior base, and it is labelled as such.
            base = await sina_index_base(symbol, prior)
        if base is None or not isfinite(base) or base <= 0:
            # The warehouse's latest accepted price implies the same base.
            row = merged.get(symbol)
            if row and row.get('points', {}).get(row.get('at')) is not None:
                base = row['last'] / (1 + row['points'][row['at']] / 100)
        if base is None or not isfinite(base) or base <= 0:
            continue
        tape = {hm: price for hm, price in merged.get(symbol, {}).get('raw', {}).items()}
        tape.update(points)
        pct = {hm: round((price / base - 1) * 100, 4) for hm, price in sorted(tape.items())}
        at = max(pct)
        merged[symbol] = dict(code=symbol, name=name,
                              source='idx_realtime+idx_bars_history+sina_public_1m',
                              prior=prior, points=pct, day=day, at=at, last=tape[at], live=True)
    order = [full[:6] for full, _ in LIVE_INDICES]
    return [merged[s] for s in order if s in merged]


async def _index_strip_refresh(day):
    try:
        rows = await _index_strip_compute(day)
        if rows:
            _strip_cache[day] = (time.monotonic(), rows)
    except Exception:  # noqa: BLE001 - 后台刷新失败时保留上一次可用快照
        pass
    finally:
        _strip_refreshing.discard(day)


async def index_strip_live(day: str, wait: float = 2.0):
    """指数条带（stale-while-revalidate）：有缓存先返回，过期就后台刷新，
    首屏与请求不再被量脉 idx_realtime 的秒级延迟卡住，也不会因为一次
    慢请求把四块指数磁贴整条清空。无缓存时最多等 `wait` 秒，之后后台
    任务继续算，算好写入缓存供下次请求/重试使用。"""
    cached = _strip_cache.get(day)
    if cached and (time.monotonic() - cached[0]) < _STRIP_TTL:
        return cached[1]
    if day not in _strip_refreshing:
        _strip_refreshing.add(day)
        asyncio.create_task(_index_strip_refresh(day))
    if not cached:
        deadline = time.monotonic() + max(0.0, wait)
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            hit = _strip_cache.get(day)
            if hit:
                return hit[1]
            if day not in _strip_refreshing:
                break
        hit = _strip_cache.get(day)
        return hit[1] if hit else []
    return cached[1]


def warm_index_strip():
    """服务启动时预热当日指数条带：用户打开今日总览时缓存已就绪。"""
    day = datetime.now(SH).date().isoformat()
    if day in _strip_cache or day in _strip_refreshing:
        return None
    _strip_refreshing.add(day)
    return asyncio.get_running_loop().create_task(_index_strip_refresh(day))


def _timeline(day, signals, rounds):
    result = defaultdict(dict)

    def add(code, when, kind, label, detail, origin):
        at = quote_time(when)
        if at and at.date().isoformat() == day:
            result[code].setdefault(kind, dict(at=at.isoformat(), label=label, detail=detail, source=origin))

    for code, at, strategy in signals:
        if strategy in ('close_auction_v2', 'hot_auction_v1'):
            add(code, at, 'auction', '竞价入选', strategy, 'wb_paper_signals')
        elif strategy == 'morning_dynamic_v2':
            add(code, at, 'pool', '进入观察', strategy, 'wb_paper_signals')
    for code, at, state, signal, reason, closed, terminal in rounds:
        if signal == 'confirmed':
            add(code, at, 'confirm', '形态确认', '首次确认记录', 'wb_sim_audit')
        if state == 'risk':
            add(code, at, 'risk', '风控受阻', reason, 'wb_sim_audit')
        if state in ('rejected', 'eliminated') or (state == 'expired' and (closed or terminal)):
            at_terminal = quote_time(terminal)
            if at_terminal and at_terminal.date().isoformat() == day and at_terminal <= quote_time(at):
                at = at_terminal
            add(code, at, 'expired', '停止观察', reason, 'wb_sim_audit')
        elif state == 'waiting' and closed:
            add(code, at, 'window', '窗口已关', '原始记录仍为等待，未判定淘汰', 'wb_sim_audit')
    return {code: sorted(rows.values(), key=lambda r: r['at']) for code, rows in result.items()}


@ttl_singleflight(seconds=45, maxsize=5)
async def _events(day):
    async with engine.connect() as c:
        signals = (await c.execute(text("""
            SELECT code,created_at,strategy FROM wb_paper_signals
            WHERE trade_date=:day AND created_at<=now() ORDER BY created_at
        """), dict(day=day))).all()
        rounds = (await c.execute(text("""
            SELECT v->>'code', a.created_at, v->>'state', v->>'signal_state', v->>'reason',
                   v->>'window_closed'='true', v->>'terminal_at' FROM wb_sim_audit a
            CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(a.payload->'decisions')='array'
                THEN a.payload->'decisions' ELSE '[]'::jsonb END) v
            WHERE a.day=:day AND a.created_at<=now() AND (v->>'signal_state'='confirmed'
               OR v->>'state' IN ('risk','rejected','eliminated') OR v->>'window_closed'='true'
               OR v->>'terminal_at' IS NOT NULL)
            ORDER BY a.created_at
        """), dict(day=day))).all()
    return _timeline(day, signals, rounds)


def _peer_points(rows):
    times = defaultdict(list)
    for stamp, pct in rows:
        hm = stamp.astimezone(SH).strftime('%H:%M')
        if ('09:30' <= hm <= '11:30' or '13:01' <= hm <= '15:00') and number(pct) is not None:
            times[hm].append(float(pct))
    return {hm: round(median(values), 4) for hm, values in times.items() if len(values) >= 2}


@ttl_singleflight(seconds=45, maxsize=80)
async def _industry(day, code):
    _, stamps, stocks, _ = (await _sessions((day,)))[day]
    industry = stocks.get(code, {}).get('industry')
    if not industry:
        return None
    others = [k for k, r in stocks.items() if k != code and r.get('industry') == industry]
    if len(others) < 2:
        return None
    async with engine.connect() as c:
        rows = (await c.execute(text("""
            SELECT minute,pct FROM wb_market_minute
            WHERE trade_date=CAST(CAST(:day AS text) AS date) AND code=ANY(CAST(:codes AS text[]))
              AND quality='ok' AND date_trunc('minute',source_at)=minute AND price>0 AND prev_close>0
              AND (minute AT TIME ZONE 'Asia/Shanghai')::date::text=:day AND observed_at<=now()
        """), dict(day=day, codes=others))).all()
    points = _peer_points(rows)
    return dict(name=industry, peers=len(others), source='wb_market_minute', points=points,
                membership_at=max(v for k, v in stamps.items() if k.startswith('stockpool_'))) if points else None


async def report(code: str, day: str):
    response = dict(code=code, day=day, events=[], benchmark=None, industry=None)
    calendar = await stored_calendar()
    if day not in calendar or day > datetime.now(SH).date().isoformat():
        return response
    prior = max((d for d in calendar if d < day), default=None)
    events, industry, benchmark = await asyncio.gather(
        _events(day), _industry(day, code), asyncio.to_thread(_index, *_benchmark(code), day, prior))
    return dict(response, events=events.get(code, []), industry=industry, benchmark=benchmark)
