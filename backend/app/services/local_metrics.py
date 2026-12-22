"""Local 量比 / 换手 fallbacks from the local daily warehouse.

The snapshot payload has two shapes upstream: the network source carries
量比(`lb`) and 换手(`hs`); the failover source (`market_quote_all`) carries
换手 as `tr` and no 量比 at all. When a batch lands in the failover shape the
screen lost the 量比 factor and every row's coverage fell below 100, so
`score` was None for the whole market. This module derives a 量比 from the
local verified daily closes (`daily_unified.sqlite3`, 5 日均额) so scoring
never depends on which upstream source answered.

Only amount-based proxies are used: `cje` is yuan in both shapes and the
daily warehouse `a` is yuan, so no lot/万手 unit guesswork is involved.
"""
import json
import sqlite3
import time
from pathlib import Path

from app.services import daily_warehouse

CACHE_SECONDS = 120
_cache = {'at': 0.0, 'by_code': {}}


def _path():
    return Path(daily_warehouse.ROOT) / 'daily_unified.sqlite3'


def _tail():
    """code -> [(day, volume, amount), ...] for the last few verified sessions."""
    now = time.monotonic()
    if _cache['by_code'] and now - _cache['at'] < CACHE_SECONDS:
        return _cache['by_code']
    path = _path()
    if not path.is_file():
        return _cache['by_code']
    out = {}
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.2) as db:
            for code, payload in db.execute(
                    "SELECT code, payload FROM series WHERE adjustment='f'"):
                try:
                    bars = json.loads(payload)
                except (TypeError, ValueError):
                    continue
                tail = []
                for bar in bars[-7:]:
                    try:
                        tail.append((str(bar.get('t')), float(bar.get('v') or 0),
                                     float(bar.get('a') or 0)))
                    except (TypeError, ValueError):
                        continue
                if tail:
                    out[str(code)] = tail
    except sqlite3.Error:
        return _cache['by_code']
    _cache.update(at=now, by_code=out)
    return out


def reset():
    _cache.update(at=0.0, by_code={})


def elapsed_minutes(at):
    """Continuous-session minutes elapsed up to `at` (Shanghai clock)."""
    minutes = at.hour * 60 + at.minute
    morning = max(0, min(minutes, 690) - 570)
    afternoon = max(0, min(minutes, 900) - 780)
    return max(1, morning + afternoon)


def volume_ratio(code, day, at, amount):
    """量比 proxy: today's per-minute amount vs the prior 5 sessions' average."""
    if not amount or amount <= 0:
        return None
    bars = [b for b in _tail().get(str(code), []) if b[0] < day and b[2] > 0]
    if len(bars) < 5:
        return None
    average = sum(b[2] for b in bars[-5:]) / 5
    if average <= 0:
        return None
    elapsed = 240 if day < at.date().isoformat() else elapsed_minutes(at)
    return round((amount / elapsed) / (average / 240), 2)


def history_bars(code):
    return len(_tail().get(str(code), []))
