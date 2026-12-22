"""Validation shared by providers and local reassembly. A gap is never an invented trade."""
from datetime import datetime
from math import isfinite

from app.services.data_evidence import SH
from app.market_hours import time_grid
from .models import BarBatch, check_code, check_day

INTRADAY = {'1m': 1, '5m': 5, '60m': 60}
# Resolutions that may render a trend/intraday session. Native hourly candles are
# stored for the 1h/4h chain but never substitute for a minute trend panel.
SESSION_INTRADAY = {'1m': 1, '5m': 5}
JUMP_WARNING = 0.10  # An observation flag, not a board-specific trading constraint.


def finite(value):
    if value is None or value == '' or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if isfinite(result) else None


def eligible_times(day, frequency, now):
    times = time_grid(INTRADAY[frequency])
    if day == now.date().isoformat():
        return [t for t in times if t <= now.strftime('%H:%M')]
    return times if day < now.date().isoformat() else []


def validate_session(code, day, frequency, rows, *, now=None, amount_mode='increment', status=None):
    """Rows must use the contract's OHLC/volume names. For cumulative feeds supply
    the raw running amount in cumulative_amount_yuan. An unexpected reset cannot
    be translated into a reliable interval amount.
    """
    check_code(code)
    check_day(day)
    if frequency not in INTRADAY or amount_mode not in ('increment', 'cumulative'):
        raise ValueError('无效分钟周期或成交额口径')
    now = now or datetime.now(SH)
    if now.tzinfo is None:
        raise ValueError('校验时间需要时区')
    now = now.astimezone(SH)
    expected = eligible_times(day, frequency, now)
    allowed = {f'{day} {hm}:00' for hm in expected}
    valid = {}
    conflicts = set()
    warnings = set()
    for source in rows:
        row = dict(source)
        stamp = row.get('time')
        if stamp not in allowed or row.get('code') != code or row.get('date') != day or row.get('frequency') != frequency:
            warnings.add('off_grid_or_wrong_symbol')
            continue
        o, h, low, c = (finite(row.get(k)) for k in ('open', 'high', 'low', 'close'))
        if None in (o, h, low, c) or not 0 < low <= min(o,c) <= max(o,c) <= h:
            warnings.add('invalid_ohlc')
            continue
        row.update(open=o, high=h, low=low, close=c)
        pc = finite(row.get('previous_close'))
        row['previous_close'] = pc if pc and pc > 0 else None
        for k in ('volume_lots', 'amount_yuan', 'cumulative_amount_yuan'):
            v = finite(row.get(k))
            if row.get(k) is not None and (v is None or v < 0):
                warnings.add('invalid_'+k)
            row[k] = v if v is not None and v >= 0 else None
        if stamp in valid and valid[stamp] != row:
            conflicts.add(stamp)
            warnings.add('conflicting_duplicate')
        valid[stamp] = row
    missing = []
    accepted = []
    amount = volume = 0.0
    previous_cum = 0.0
    previous_price = None
    raw_mode = amount_mode == 'cumulative'
    for hm in expected:
        stamp = f'{day} {hm}:00'
        row = valid.get(stamp)
        if row is None or stamp in conflicts:
            missing.append(hm)
            amount = volume = previous_cum = None
            previous_price = None
            continue
        price = row['close']
        if previous_price and abs(price / previous_price - 1) > JUMP_WARNING:
            warnings.add('price_jump:'+hm)
        previous_price = price
        if raw_mode:
            raw = row['cumulative_amount_yuan']
            decrease = raw is not None and previous_cum is not None and raw < previous_cum
            if decrease:
                warnings.add('cumulative_amount_decreased:'+hm)
            row['amount_yuan'] = raw-previous_cum if raw is not None and previous_cum is not None and not decrease else None
            previous_cum = raw
        delta = row['amount_yuan']
        lots = row['volume_lots']
        if lots is not None and delta is not None and (lots==0)!=(delta==0):
            warnings.add('volume_amount_mismatch:'+hm)
            # Either amount or volume is wrong; it cannot support a volume-weighted price.
            lots = row['volume_lots'] = None
            delta = row['amount_yuan'] = None
        amount = amount + delta if amount is not None and delta is not None else None
        volume = volume + lots if volume is not None and lots is not None else None
        row.update(cumulative_amount_yuan=amount, cumulative_volume_lots=volume,
                   avg_price=round(amount/(100*volume),4) if amount is not None and volume else None)
        accepted.append(row)
    last = accepted[-1]['time'] if accepted else None
    # On an active day allow a single publishing interval. At 11:30/15:00 the
    # expected boundary is the last actual market bar, even through lunch.
    delayed = bool(expected and day == now.date().isoformat() and
                   (not last or len(expected) >= 2 and last[11:16] < expected[-2]))
    quality = dict(date=day, expected=len(expected), observed=len(accepted), missing_times=missing,
                   warnings=sorted(warnings), as_of=last, stale=delayed,
                   observed_at=now.isoformat(), amount_mode='increment', timezone='Asia/Shanghai',
                   status=('partial' if missing else 'ready') if accepted else (status or ('missing' if expected else 'pending')))
    return BarBatch(code, frequency, accepted, quality)
