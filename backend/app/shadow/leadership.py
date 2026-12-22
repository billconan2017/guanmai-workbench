"""Industry leadership evidence as of the latest closed limit-up pool.

The caller supplies five consecutive, receipt-verified exchange sessions.  Later
seals describe ordering within those pools, never causation or a trade signal.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
import re

from app.liangmai.parsing import number, source_date


@dataclass(frozen=True)
class _Seal:
    code: str
    name: str
    sector: str
    first: str
    last: str
    height: int
    breaks: int
    amount: float
    price: float


def _clock(value):
    raw = str(value)
    if re.fullmatch(r'[0-9]{5,6}', raw):
        raw = raw.zfill(6)
        raw = f'{raw[:2]}:{raw[2:4]}:{raw[4:]}'
    if (re.fullmatch(r'[0-9]{2}:[0-5][0-9]:[0-5][0-9]', raw)
            and (raw == '09:25:00' or '09:30:00' <= raw <= '11:30:00' or '13:00:00' <= raw <= '15:00:00')):
        return raw
    return None


def _seal(row, day, sector):
    code, name = row.get('dm'), str(row.get('mc') or '').strip()
    if (not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code) or not name
            or any(source_date(row[k]) != day for k in ('date','trade_date','tradeDate','t') if row.get(k))):
        return None
    first, last = _clock(row.get('fbt')), _clock(row.get('lbt'))
    if not first or not last or first > last:
        return None
    if any(isinstance(row.get(k), bool) for k in ('lbc','zbc','p','cje')):
        return None
    height, breaks, price, amount = (number(row.get(k)) for k in ('lbc','zbc','p','cje'))
    if (not height or not height.is_integer() or height < 1 or breaks is None
            or not breaks.is_integer() or breaks < 0 or not price or price <= 0
            or not amount or amount <= 0):
        return None
    return _Seal(code, name, sector, first, last, int(height), int(breaks), amount, price)


def _series(history):
    if len(history) != 5:
        return None
    days, series = [], []
    identities = defaultdict(set)
    for day, pool in history:
        if (not day or source_date(day) != day or (days and day <= days[-1])
                or date.fromisoformat(day).weekday() > 4 or not isinstance(pool, list) or not pool
                or not all(isinstance(r, dict) for r in pool)):
            return None
        days.append(day)
        frame, invalid = defaultdict(list), set()
        counts = Counter(str(r.get('dm')) for r in pool)
        for raw in pool:
            sector = str(raw.get('hy') or '').strip()
            if sector in ('', '-', '--', '未知', '未分类', '未归类', '其他', '其它'):
                continue
            row = _seal(raw, day, sector)
            # Removing just a malformed earlier row could promote a runner-up.
            if not row or counts[row.code] != 1:
                invalid.add(sector)
                continue
            identities[row.code].add((row.name, row.sector))
            frame[sector].append(row)
        if not frame:
            return None
        series.append({k: sorted(v, key=lambda r:r.first) for k,v in frame.items() if k not in invalid})
    # Do not move an old seal or next-day addition into a new industry.
    for frame in series:
        for sector, rows in list(frame.items()):
            if any(len(identities[r.code]) != 1 for r in rows):
                del frame[sector]
    return days, series


def _evidence(days, groups, i, code):
    group = groups[i]
    if not group or group[0].code != code:
        return None
    first = group[0]
    if len(group) > 1 and group[1].first == first.first:
        return None
    # Require a durable seal before a follower's first seal, not an early
    # touch by a stock that only got back to the limit much later.
    later = [r.code for r in group[1:] if r.first > first.last]
    new = []
    if i < 4 and groups[i+1]:
        existing = {r.code for r in group}
        new = [r.code for r in groups[i+1] if r.code not in existing and r.height == 1]
    if not later and not new:
        return None
    return dict(day=days[i], first_at=first.first, locked_at=first.last,
                rank=1, members=len(group), followers=later, next_new=new)


def _find(history, watch):
    series = _series(history)
    if not series:
        return {}
    days, frames = series
    result = {}
    for sector, anchor in frames[-1].items():
        leader = anchor[0]
        code = leader.code
        groups = [frame.get(sector, []) for frame in frames]
        current = _evidence(days, groups, 4, code)
        if not current:
            continue
        prior = [e for i in range(4) if (e := _evidence(days, groups, i, code))]
        active = [days[i] for i in range(4) if groups[i]]
        peers = {r.code for group in groups[:-1] for r in group if r.code != code}
        followers = current['followers']
        if leader.height == 1 and any(r.code == code for r in groups[-2]):
            continue
        if prior:
            # At least two first-place observations with follow-through. Board
            # height and turnover are reported, never used to win a tie.
            if watch:
                continue
            kind = '板块阶段龙'
            why = f'近5日有{len(prior)+1}次同业率先封板并出现后续同业涨停'
        else:
            if (leader.height != 1 or leader.first > '10:00:00' or leader.breaks
                    or leader.last != leader.first or len(followers) < 2):
                continue
            sustained = bool(groups[-2] and len(active) >= 2 and len(peers) >= 2)
            if watch == sustained:
                continue
            kind = '首板待观察' if watch else '首板启动龙'
            why = ('行业持续性待隔日核验' if watch else f'此前4日行业有{len(active)}日涨停且延续至昨日')
            why += '，今日首板率先封住未开板'
        later_external = sum(r.first > leader.last for k, rows in frames[-1].items()
                             if k != sector for r in rows)
        result[code] = dict(kind=kind, industry=sector, anchor_day=days[-1], eligible=not watch,
                            reason=f'{why}，当日随后{len(followers)}只同业封板',
                            followers=len(followers), follower_codes=followers, active_days=active+[days[-1]],
                            evidence=prior+[current], name=leader.name, first_at=leader.first, last_at=leader.last,
                            height=leader.height, turnover=leader.amount, price=leader.price, breaks=leader.breaks,
                            market_observation=dict(other_industries_later=later_external,
                                                    note='跨行业先后顺序仅作观察，不推断带动大盘'))
    return result


def identify(history: list[tuple[str, list[dict]]]) -> dict[str, dict]:
    """Only confirmed industry identities, never pending new-sector starts."""
    return _find(history, watch=False)


def watch_starts(history: list[tuple[str, list[dict]]]) -> dict[str, dict]:
    """Early first boards without confirmed persistence. No execution permission."""
    return _find(history, watch=True)


def verified(board, code, day):
    if not isinstance(board, dict) or board.get('code') != code:
        return False
    proof = board.get('identity') or {}
    followers = proof.get('follower_codes') or []
    return bool(proof.get('eligible') is True and proof.get('kind') in ('板块阶段龙','首板启动龙')
                and proof.get('industry') and followers and code not in followers
                and proof.get('followers') == len(set(followers)) == len(followers)
                and '2000-01-01' < str(proof.get('anchor_day','')) < str(board.get('signal_day','')) < day)


def resonance(proof, changes, breadth):
    """Compare a predeclared peer basket to the market, never the candidate itself."""
    peers=proof['follower_codes']
    if not breadth.get('ok') or not all(k in changes for k in peers):
        return None
    up=sum(changes[k]>0 for k in peers)
    return dict(batch=breadth['batch'], at=breadth['asof'], up=up, n=len(peers),
                market_up=breadth['up'], market_n=breadth['n'],
                confirmed=(2*up>len(peers) and up*breadth['n']>=breadth['up']*len(peers)))
