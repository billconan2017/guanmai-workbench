"""1m source transport and exchange-time normalization."""
import logging
from datetime import datetime, timedelta

from math import isfinite
from app.services.data_evidence import SH, quote_time

log = logging.getLogger(__name__)
SOURCE_API = 'youzi_xmin_1m'
BATCH_ID = 'youzi1m'
SETTLE_GUARD = timedelta(seconds=5)  # 收盘标签到点后留 5s 厂商落地余量

def parse_bars(rows, code, day, now):
    """Normalized XMIN rows -> completed, validated minute rows.

    Right label T covers [T-1min, T): T is already the interval end, so the row
    is published at minute=source_at=T (same end-label convention as the sina
    leg) and the SQL leg stores minute = T-1min (left label). The 09:30 auction
    bar is merged into the 09:31 bar (open/high/low span both, volume/amount
    additive, close stays the continuous minute's); a lone auction bar without
    its first continuous minute is dropped.
    """
    bars = {}
    for raw in rows or []:
        if not isinstance(raw, dict) or str(raw.get('code') or '') != code:
            continue
        stamp = quote_time(raw.get('t'))
        if stamp is None or stamp.date().isoformat() != day or stamp.second or stamp.microsecond:
            continue
        hm = stamp.strftime('%H:%M')
        if not (hm == '09:30' or '09:31' <= hm <= '11:30' or '13:01' <= hm <= '15:00'):
            continue
        o, h, l, c = (raw.get(k) for k in ('open', 'high', 'low', 'close'))
        lots, amount = raw.get('volume'), raw.get('amount')
        if None in (o, h, l, c) or lots is None or amount is None:
            continue
        try:
            o, h, l, c, lots, amount = (float(v) for v in (o, h, l, c, lots, amount))
        except (TypeError, ValueError):
            continue
        if not all(isfinite(x) for x in (o,h,l,c,lots,amount)):
            continue
        if not (o > 0 and 0 < l <= min(o, c) <= max(o, c) <= h) or lots < 0 or amount < 0:
            continue
        # A rounded zero against a positive counter is unknown, not a
        # verified no-trade minute. Preserve the independently reported leg.
        if (lots == 0) != (amount == 0):
            lots, amount = lots or None, amount or None
        # volume 已是手，amount 已是元：这条腿不做任何量纲换算。
        bars[hm] = dict(stamp=stamp, open=o, high=h, low=l, price=c, volume=lots, amount=amount)
    auction = bars.pop('09:30', None)
    # The 09:30 non-traded quote may include indicative high/low prices
    # (920159, 2026-12-21). It must not widen the first traded candle.
    if auction and auction['volume']==0 and auction['amount']==0:
        auction = None
    first = bars.get('09:31')
    if auction and first:
        first['open'] = auction['open']
        first['high'] = max(first['high'], auction['high'])
        first['low'] = min(first['low'], auction['low'])
        for key in ('volume','amount'):
            first[key] = (first[key]+auction[key] if None not in (first[key],auction[key]) else None)
    out = []
    for hm in sorted(bars):
        bar = bars[hm]
        if bar['stamp'] + SETTLE_GUARD > now:
            continue  # 收盘标签未到（或厂商尚未落地）：还在长的 bar 一律不收
        # 发布标签 = 本表统一约定（与 sina 腿一致）：minute=source_at=区间结束。
        # 柚子右标签 T 本身就是区间结束，SQL 腿减 1 分钟落左标签 T-1min。
        end = bar['stamp']
        out.append(dict(src='youzi', fetched_at=now.isoformat(), auction_included=bool(auction and hm == '09:31'),
                        minute=end.isoformat(), open=bar['open'], high=bar['high'],
                        low=bar['low'], price=bar['price'], volume=bar['volume'],
                        amount=bar['amount'], source_at=end.isoformat()))
    return out


async def fetch_minutes(codes, day, now):
    """One XMIN transport for <=20 codes; returns {code: [row, ...]}."""
    from app.youzi import market as youzi_market
    result = await youzi_market.minute(codes, period='1', date=day)
    if not result.get('ok') or result.get('status') != 'ready':
        log.warning('柚子分钟补洞未就绪 %s: %s', day, result.get('reason') or result.get('code'))
        return {}
    series = result.get('series') or {}
    received = datetime.now(SH)
    return {code: parse_bars(series.get(code), code, day, received) for code in codes}
