"""Collector-only THS industry and concept reference. Never a source of minute bars."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import tempfile
import os
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
import httpx

SH = ZoneInfo("Asia/Shanghai")
SOURCE = "fuyao"
PATH = "/api/a-share-index/constituents/ths-index-list-by-stock"
URL = "https://fuyao.aicubes.cn" + PATH
MAX_BATCH = 100


class ReferenceUnavailable(RuntimeError):
    """Messages must never contain the vendor body, credentials or request headers."""


def _quota_dir():
    base = Path(os.environ.get('GUANMAI_CHART_ROOT') or
                Path.home()/'.local/share/guanmai/warehouse/chart_bars')
    return Path(os.environ.get('GUANMAI_FUYAO_ROOT') or base.parent/'derived/fuyao')


def _record(path, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as tmp:
        json.dump(state, tmp, allow_nan=False)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


class _Throttled(ReferenceUnavailable):
    pass


@contextmanager
def quota(kind):
    """One serialized, metered API call across collectors and CLI, never a signed-object GET.

    The provider does not publish the account's numerical caps. One request per
    second is our own pacing. Never persist headers, URLs or provider messages.
    """
    root = _quota_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root/'quota.json'
    with (root/'quota.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = json.loads(path.read_text())
        except FileNotFoundError:
            state = {}
        except ValueError:
            raise ReferenceUnavailable('quota record invalid') from None
        now = datetime.fromtimestamp(time.time(), SH)
        today = now.date().isoformat()
        if state.get('day') != today:
            state = dict(day=today, calls={}, throttled=0, next_at=state.get('next_at', 0))
        if state.get('daily_limited'):
            raise ReferenceUnavailable('daily_limited')
        wait = state.get('next_at', 0) - now.timestamp()
        if wait > 15:
            raise ReferenceUnavailable('quota cooldown')
        if wait > 0:
            time.sleep(wait)
        state['next_at'] = time.time() + 1
        state['calls'][kind] = state['calls'].get(kind, 0) + 1
        _record(path, state)

        def observe(response):
            try:
                data = response.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            if response.status_code != 429 and str(data.get('code')) != '4001':
                if state.get('streak') and response.status_code == 200 and data.get('code') == 0:
                    state['streak'] = 0
                    _record(path, state)
                return
            state['throttled'] += 1
            state['streak'] = min(7, state.get('streak', 0) + 1)
            hint = response.headers.get('Retry-After', '')
            delay = max(2**(state['streak']-1), int(hint) if hint.isdigit() else 0)
            state['daily_limited'] = 'daily_limited' in str(data.get('message', '')).lower()
            state['next_at'] = time.time() + delay
            _record(path, state)
            if state['daily_limited']:
                raise ReferenceUnavailable('daily_limited')
            raise _Throttled('rate_limited')

        yield observe


def full_code(code):
    code = str(code)
    if not re.fullmatch(r"(?:00|30|60|68|43|83|87|88|92)\d{4}", code):
        raise ValueError("not an A-share code")
    exchange = "SH" if code.startswith("6") else "SZ" if code.startswith(("0", "3")) else "BJ"
    return f"{code}.{exchange}"


def _credential():
    path = Path.home() / ".config/guanmai/fuyao.env"
    try:
        st = path.stat()
        if path.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ReferenceUnavailable("fuyao configuration permissions")
        value = dotenv_values(path, interpolate=False).get("HITHINK_FINANCE_API_KEY")
    except (OSError, UnicodeError):
        raise ReferenceUnavailable("fuyao configuration unavailable") from None
    if not value or not value.isascii() or any(c.isspace() for c in value):
        raise ReferenceUnavailable("fuyao configuration invalid")
    return value


def normalize(items, codes, received):
    """One unambiguous 881 membership per requested ticker, never 884/886."""
    if not isinstance(items, list):
        raise ReferenceUnavailable("industry list missing")
    expected = {full_code(code): code for code in codes}
    rows = {r["thscode"]: r for r in items if isinstance(r, dict)
            and isinstance(r.get("thscode"), str) and r["thscode"] in expected}
    counts = Counter(r["thscode"] for r in items if isinstance(r, dict)
                     and isinstance(r.get("thscode"), str) and r["thscode"] in expected)
    stocks, gaps = {}, {}
    for ticker, code in expected.items():
        if counts[ticker] != 1:
            gaps[code] = "missing_symbol" if not counts[ticker] else "duplicate_symbol"
            continue
        members = rows[ticker].get("index_list")
        if not isinstance(members, list):
            gaps[code] = "invalid_memberships"
            continue
        choices = {(x["thscode"][:6], x["name"].strip()) for x in members
                   if isinstance(x, dict) and x.get("type") == "industry"
                   and re.fullmatch(r"881\d{3}\.TI", str(x.get("thscode")))
                   and isinstance(x.get("name"), str) and x["name"].strip()}
        if len(choices) != 1:
            gaps[code] = "ambiguous_881" if choices else "no_881"
            continue
        board_code, name = choices.pop()
        stocks[code] = dict(board=name, board_code=board_code, src=SOURCE,
                            fetched_at=received.astimezone(SH).isoformat(), evidence=PATH)
    return stocks, gaps


def normalize_concepts(items, codes, received):
    """Keep the provider identity. Current classifications have no historical date."""
    if not isinstance(items, list):
        raise ReferenceUnavailable("concept list missing")
    by_symbol = {}
    for r in items:
        if isinstance(r, dict) and isinstance(r.get("thscode"), str):
            by_symbol.setdefault(r["thscode"], []).append(r)
    stocks, gaps = {}, {}
    for code in codes:
        rows = by_symbol.get(full_code(code), [])
        if len(rows) != 1:
            gaps[code] = "duplicate_symbol" if rows else "missing_symbol"
            continue
        members = rows[0].get("index_list")
        if not isinstance(members, list):
            gaps[code] = "invalid_memberships"
            continue
        boards = {}
        for m in members:
            if not isinstance(m, dict) or m.get("type") != "cn_concept":
                continue
            key, name = m.get("thscode"), m.get("name")
            if (not re.fullmatch(r"88[56]\d{3}\.TI", str(key))
                    or not isinstance(name, str) or not name.strip()):
                continue
            if boards.setdefault(key, name.strip()) != name.strip():
                boards.clear()
                break
        if boards:
            stocks[code] = dict(at=received.astimezone(SH).isoformat(), boards=boards)
        else:
            gaps[code] = "no_verified_concept"
    return stocks, gaps


def lookup(codes, *, kind="industry"):
    """Serial, bounded retries. The caller owns persistence and fallback policy."""
    if kind not in ("industry", "cn_concept"):
        raise ValueError("unsupported membership type")
    parser = normalize if kind == "industry" else normalize_concepts
    codes = sorted(set(codes))
    tickers = [full_code(c) for c in codes]
    result = dict(stocks={}, gaps={}, calls=0, receipts=[])
    if not codes:
        return result
    credential = _credential()
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        for start in range(0, len(codes), MAX_BATCH):
            batch = codes[start:start+MAX_BATCH]
            params = {"type": kind, "thscode": ",".join(tickers[start:start+MAX_BATCH])}
            for attempt in range(3):
                t = time.monotonic()
                try:
                    with quota(kind) as observe:
                        result["calls"] += 1
                        response = client.get(URL, params=params, headers={"X-api-key": credential})
                        observe(response)
                except _Throttled:
                    if attempt == 2:
                        raise ReferenceUnavailable("industry quota reached") from None
                    continue
                except httpx.HTTPError:
                    raise ReferenceUnavailable("industry transport failure") from None
                received = datetime.now(SH)
                try:
                    envelope = response.json() if response.status_code == 200 else {}
                except ValueError:
                    raise ReferenceUnavailable("invalid industry response") from None
                if not isinstance(envelope, dict):
                    raise ReferenceUnavailable("invalid industry response")
                status = response.status_code
                code = envelope.get("code")
                if status != 200 or type(code) is not int or code != 0:
                    raise ReferenceUnavailable(f"industry request rejected (HTTP {status})")
                data = envelope.get("data")
                stocks, gaps = parser(data.get("item") if isinstance(data, dict) else None,
                                         batch, received)
                result["stocks"].update(stocks)
                result["gaps"].update(gaps)
                result["receipts"].append(dict(fetched_at=received.isoformat(), status=status,
                    code=code, requested=len(batch), matched=len(stocks), gaps=len(gaps),
                    elapsed_ms=round(1000*(time.monotonic()-t))))
                break
    return result
