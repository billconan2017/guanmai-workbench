"""Cross-check a vendor-supplied daily band for prospective simulated entries.

The Youzi book has NO exchange timestamp. It is never a fill price. Require a
fresh timestamped Liangmai quote, matching base and opening, ordinary instrument
identity, and agreement with the daily rule. Veto conflicting THS evidence.
"""

import asyncio
import logging
from copy import deepcopy
from datetime import datetime
from app.services.data_evidence import SH, quote_time
from app.services.exit_limits import MAIN, _price, _quote_ok, _same_code, _symbol
from app.services.limit_calculation import reference_limits
from app.liangmai.parsing import number

SOURCE = "youzi_book_crosschecked"
log = logging.getLogger(__name__)
# One instrument's price bands, never the book price or a trading signal.
_bands = {}


def _open(t):
    hm = t.strftime("%H:%M:%S")
    return "09:30:00" <= hm <= "11:30:00" or "13:00:00" <= hm <= "15:00:00"


def _ths_check(panel, code, day, now, base, opening):
    if panel and panel.get("reason") == "invalid_snapshot":
        return None
    if not panel or panel.get("status") not in ("ready", "partial"):
        return {}
    rows = [row for row in panel.get("items", []) if row.get("code") == code]
    if not rows:
        return {}
    if (
        len(rows) != 1
        or panel.get("day") != day
        or panel.get("source") != "fuyao"
        or panel.get("kind") != "auction"
    ):
        return None
    r = rows[0]
    seen, provider = (quote_time(panel.get(k)) for k in ("received_at", "provider_at"))
    if (
        not seen
        or not provider
        or not (
            provider.date() == seen.date() == now.date() and provider <= seen <= now
        )
    ):
        return None
    if (
        r.get("thscode") != _symbol(code)
        or _price(r.get("pre_close_price")) != base
        or _price(r.get("open_price")) != opening
    ):
        return None
    return dict(
        provider_at=provider.isoformat(),
        received_at=seen.isoformat(),
        base=base,
        opening=opening,
    )


def crosscheck(
    code, day, identity, quote, book, *, requested, received, now, panel=None
):
    """Pure validator. No daily-bar, backfill or exit-only proof can self-authorize."""
    if (
        not MAIN.fullmatch(code)
        or not identity
        or not identity.get("listing")
        or not identity.get("name")
        or identity["listing"] >= day
        or not _quote_ok(quote, code, now)
        or quote.get("src") == "youzi"
        or quote.get("quote_source") not in (None, "market_quote_multi")
        or day != now.date().isoformat()
        or now.date() != received.date()
        or requested.date() != now.date()
        or not _open(requested)
        or not _open(now)
        or not requested <= received <= now
        or (now - requested).total_seconds() > 15
    ):
        return []
    src = quote_time(quote.get("t"))
    if (
        not src
        or src.date() != now.date()
        or not _open(src)
        or not 0 <= (now - src).total_seconds() <= 120
        or (number(quote.get("v")) or 0) <= 0
        or number(quote.get("sf", 0)) != 0
    ):
        return []
    if not isinstance(book, list) or len(book) != 1 or not isinstance(book[0], dict):
        return []
    r = book[0]
    if str(r.get("代码")) not in (code, _symbol(code)):
        return []
    # No synthetic exchange time. Reject a stale vendor date if one is added.
    for key in ("date", "日期", "trade_date", "交易日期", "uptime", "更新时间", "t"):
        if key in r and str(r[key]).replace("-", "")[:8] != day.replace("-", ""):
            return []
    upper, lower, base, opening = (
        _price(r.get(k)) for k in ("涨停", "跌停", "昨收", "今开")
    )
    if not all((upper, lower, base, opening)) or not lower < base < upper:
        return []
    if base != _price(quote.get("yc")) or opening != _price(quote.get("o")):
        return []
    for row, keys in ((r, ("最低", "最新", "最高")), (quote, ("l", "p", "h"))):
        low, price, high = (_price(row.get(k)) for k in keys)
        if (
            not all((low, price, high))
            or not lower
            <= low
            <= min(opening, price)
            <= max(price, opening)
            <= high
            <= upper
        ):
            return []
    ref = reference_limits(code, identity["name"], quote, day, upper)
    if ref.get("status") != "calculated" or ref.get("lower") != lower:
        return []
    ths = _ths_check(panel, code, day, now, base, opening)
    if ths is None:
        return []
    return [
        dict(
            t=day,
            code=code,
            h=upper,
            l=lower,
            base=base,
            opening=opening,
            source=SOURCE,
            name=identity["name"],
            listing_date=identity["listing"],
            execution_eligible=True,
            quote_at=src.isoformat(),
            observed_at=now.isoformat(),
            quote_source="market_quote_multi",
            book_api="api_stock_bid_ask_tick",
            book_source_at=None,
            book_received_at=received.isoformat(),
            requested_at=requested.isoformat(),
            rule="ordinary-a-2026",
            fuyao_auction=ths or None,
        )
    ]


def usable(proof, code, day, now, quote):
    """Daily bands may be reused later on this day, never the underlying quote."""
    seen = quote_time(proof.get("observed_at"))
    src = quote_time(quote.get("t"))
    received = quote_time(proof.get("book_received_at"))
    ref = reference_limits(code, proof.get("name"), quote, day, proof.get("h"))
    return bool(
        proof.get("source") == SOURCE
        and proof.get("code") == code
        and proof.get("t") == day
        and proof.get("execution_eligible") is True
        and not proof.get("exit_only")
        and proof.get("book_api") == "api_stock_bid_ask_tick"
        and proof.get("quote_source") == "market_quote_multi"
        and received
        and seen
        and src
        and received <= seen <= now
        and received.date() == seen.date() == src.date() == now.date()
        and _open(src)
        and _open(now)
        and _quote_ok(quote, code, now)
        and quote.get("src") != "youzi"
        and quote.get("quote_source") in (None, "market_quote_multi")
        and ref.get("status") == "calculated"
        and ref["lower"] == proof.get("l")
        and proof.get("base") == _price(quote.get("yc"))
        and proof.get("opening") == _price(quote.get("o"))
        and 0 < (number(proof.get("l")) or 0) < (number(proof.get("h")) or 0)
    )


async def lookup(code, day, identity, quote):
    from app.youzi.client import youzi
    from app.youzi.market import BID_ASK_PATH
    from app.services import fuyao_panels
    from app.services.disclosure_guard import screening, block_for

    now = datetime.now(SH)
    if (
        not identity
        or not youzi.configured()
        or now.date().isoformat() != day
        or not _open(now)
    ):
        return []
    try:
        warnings = await asyncio.to_thread(screening, day, now)
        if warnings["status"] != "ready" or block_for(warnings, code, identity["name"]):
            return []
        prior = _bands.get(code)
        if prior and prior["t"] == day:
            # Revalidate identity and *current* quote. Do not recover from an
            # intra-day contradiction by substituting another provider.
            if (
                prior["name"] != identity["name"]
                or prior["listing_date"] != identity["listing"]
                or not usable(prior, code, day, now, quote)
            ):
                return []
            panel = await asyncio.to_thread(fuyao_panels.read, "auction", day)
            if (
                _ths_check(panel, code, day, now, prior["base"], prior["opening"])
                is None
            ):
                return []
            return [deepcopy(prior)]
        requested = datetime.now(SH)
        result = await asyncio.wait_for(
            youzi.call(BID_ASK_PATH, {"codes": code}, method="POST", ttl=0, timeout=6),
            6.5,
        )
        received = datetime.now(SH)
        if (
            not result.get("ok")
            or result.get("code") != 0
            or result.get("_meta", {}).get("httpStatus") != 200
        ):
            return []
        panel = await asyncio.to_thread(fuyao_panels.read, "auction", day)
        verified = crosscheck(
            code,
            day,
            identity,
            quote,
            result.get("data") or [],
            requested=requested,
            received=received,
            now=datetime.now(SH),
            panel=panel,
        )
        if verified:
            _bands[code] = deepcopy(verified[0])
        return verified
    except Exception as error:
        log.warning("Entry band unavailable for %s (%s)", code, type(error).__name__)
        return []
