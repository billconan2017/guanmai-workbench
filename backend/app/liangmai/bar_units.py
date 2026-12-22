"""Pure validation of the source volume unit against price and turnover."""
from .parsing import number


def snapshot_lots(price, volume, amount):
    """Identify the unit of each cumulative counter independently, before subtraction.

    The turnover is in yuan. The same gateway can switch between 手 and 万手
    inside a session. A price or turnover alone cannot prove the unit.
    """
    p, v, a = number(price), number(volume), number(amount)
    if not p or not v or not a or min(p, v, a) <= 0:
        return None
    ratio = a / p / v
    if 40 <= ratio <= 300:
        return v
    if 400_000 <= ratio <= 3_000_000:
        return round(v * 10_000, 8)
    return None


def sampled_delta(before, after, amount):
    """Differences of verified counters only. A rounded zero with turnover is unknown."""
    if before is None or after is None or after < before:
        return None
    qty = round(after - before, 8)
    if amount is not None and (amount < 0 or (qty == 0) != (amount == 0)):
        return None
    return qty


def verified_lots(bars):
    """Distinguish raw shares from lots via turnover/volume vs independently observed prices."""
    active = [b for b in bars if b['a'] is not None and b['a']>0 and b['v'] is not None and b['v']>0
              and b.get('h') is not None and b.get('l') is not None]
    if not active:
        return False
    agree = 0
    for b in active:
        mean = b['a']/(100*b['v'])
        # Published minute volume is rounded to whole lots; allow a half-lot at each boundary.
        tolerance = .011 + b['h']*.5/b['v']
        agree += b['l']-tolerance <= mean <= b['h']+tolerance
    return agree >= .9*len(active)
