"""Dated stock-pool observations for review only; no signals or strategy inputs."""
import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from app.chart_feed.market_snapshots import SnapshotStore
from app.liangmai.parsing import number, records, source_date
from app.services import sector_evolution as se
from app.services.data_evidence import SH, quote_time
from app.services.market_mood import height
from app.services.market_panels import monitor_code
from app.services.market_session import session_state, stored_calendar

WINDOWS = (5, 10, 20)
BASELINE = 20
MIN_SAMPLE = 10
METHOD = {
    'phase': '按涨停家数、封板率各自在此前20个交易日的分位取平均，同值按半数计。'
             '有效收盘日少于10日待核。两项均≤20分位为冰点，均≥80为高潮，'
             '其余按两项较昨同升、同降或背离标为升温、退潮或分歧。仅描述涨停池，不代表散户持仓或买卖信号。',
    'promotion': '昨日各梯队为母集，今日同股连板数恰好增加一才算晋级。'
                 '七板及以上合并统计，不设高度上限。未再上榜不等于可成交亏损。',
    'industry': '使用当日行业，连续日按窗口内每日有涨停股计。新增为昨日全涨停池未出现的标的。'
                '最高板并列展示，不推断唯一龙头。',
    'source': '仅使用同交易日收件。封板率按涨停数除以涨停与炸板去重总数。'
              '盘中为暂列，历史收件时间不等于信号时间。',
}


def _pct(n, total):
    return round(100 * n / total, 2) if total and n is not None else None


def _clock(value, at):
    raw = str(value or '').replace(':', '')
    if len(raw) != 6 or not raw.isascii() or not raw.isdigit():
        return None
    stamp = f'{raw[:2]}:{raw[2:4]}:{raw[4:]}'
    if (int(raw[2:4]) < 60 and int(raw[4:]) < 60 and
            ('09:25:00' <= stamp <= '11:30:00' or '13:00:00' <= stamp <= '15:00:00')
            and stamp <= at.strftime('%H:%M:%S')):
        return stamp
    return None


def _stock(r, code, day, at, limit):
    first = _clock(r.get('fbt'), at)
    last = _clock(r.get('lbt'), at) if limit else None
    breaks = number(r.get('zbc'))
    amount = number(r.get('cje'))
    return dict(day=day, code=code, name=r.get('mc') or code,
                industry=str(r.get('hy') or '').strip() or None,
                height=height(r) if limit else None, previous_height=None,
                change_pct=number(r.get('zf' if limit else 'zdf')),
                turnover=amount if amount is not None and amount >= 0 else None,
                first_at=first, last_at=last if not first or (last and last >= first) else None,
                open_count=int(breaks) if breaks is not None and breaks >= 0 and breaks.is_integer() else None)


def _pool(day, source, rows, stamp, as_of, gaps):
    label = '涨停' if source == se.LIMIT else '炸板'
    at = quote_time(stamp)
    if not at or at.date().isoformat() != day or at > as_of or at.strftime('%H:%M') < '09:25' or not rows:
        gaps.append(label + '池缺少当日收件')
        return {}, None
    members = {}
    for row in rows:
        code = monitor_code(row.get('dm'))
        if not code or any(source_date(row[k]) != day for k in ('date','trade_date','tradeDate','t') if row.get(k)):
            gaps.append(label + '池代码或日期冲突')
            return {}, None
        member = _stock(row, code, day, at, source == se.LIMIT)
        if code in members and members[code] != member:
            gaps.append(f'{label}池 {code} 存在冲突记录')
            return {}, None
        members[code] = member
    return members, at


def _ordered(rows):
    return sorted(rows, key=lambda s: (-(s['height'] or 0), s['first_at'] or '99', s['code']))


@dataclass
class _Frame:
    info: dict
    up: dict
    broken: dict
    by_sector: dict
    reliable: bool
    sector_known: bool
    closed_up: bool


def _with_archives(days, sessions, as_of, store):
    """Read the intraday parquet when later than history; never mutate the shared cache."""
    result = {}
    for day in days:
        evidence, stamps = sessions.get(day, ({}, {}))[:2]
        current = {api: quote_time(stamps.get(api)) for api in (se.LIMIT, se.BROKEN)}
        history = {api: evidence.get(api) for api in current}
        origins = {api: 'wb_evidence_history' for api in current if history[api]}
        if not all(t and t.date().isoformat() == day and t.hour >= 15 and t <= as_of
                   and history[api] for api, t in current.items()):
            snapshot = store.read('mood-snapshot', day)
            if snapshot and snapshot.body.get('day') == day:
                for api, old in current.items():
                    payload, stamp = snapshot.sources.get(api,(None,None))
                    at = quote_time(stamp)
                    if not at or at > as_of or at.date().isoformat() != day:
                        continue
                    if old and old.date().isoformat() == day and at <= old <= as_of and history[api]:
                        continue
                    if rows := records(payload):
                        history[api],current[api],origins[api] = rows,at,'mood-snapshot'
        result[day] = history, current, origins
    return result


def _frame(day, session, as_of):
    sources, stamps = session[:2]
    gaps = []
    up, a = _pool(day, se.LIMIT, sources.get(se.LIMIT), stamps.get(se.LIMIT), as_of, gaps)
    broken, b = _pool(day, se.BROKEN, sources.get(se.BROKEN), stamps.get(se.BROKEN), as_of, gaps)
    duplicates = len(up.keys() & broken.keys())
    if duplicates:
        gaps.append(f'涨停、炸板池重叠 {duplicates} 只，封板率待核')
    heights = Counter(v['height'] for v in up.values())
    if heights[None]:
        gaps.append(f'{heights[None]} 只连板高度未核实')
    known = bool(a and not heights[None])
    by_sector = defaultdict(list)
    for r in up.values():
        by_sector[r['industry']].append(r)
    if None in by_sector:
        gaps.append(f'{len(by_sector[None])} 只缺当日行业')
    final = bool(a and b and min(a,b).hour >= 15)
    if day < as_of.date().isoformat() and any(t and t.hour < 15 for t in (a, b)):
        gaps.append('仅有盘中收件，未核实收盘')
    info = dict(day=day, limit_up=len(up) if a else None, broken=len(broken) if b else None,
                seal_rate=_pct(len(up),len(up)+len(broken)) if a and b and not duplicates else None,
                height=max(heights) if known else None, first=heights[1] if known else None,
                consecutive=len(up)-heights[1] if known else None,
                received_at=max((t.isoformat() for t in (a,b) if t),default=None),
                limit_at=a.isoformat() if a else None, broken_at=b.isoformat() if b else None,
                final=final, gaps=gaps, sources=session[2] if len(session)==3 else {})
    return _Frame(info, up, broken, by_sector, known, bool(a) and None not in by_sector, bool(a and a.hour >= 15))


def _promotions(prev, cur):
    data = cur.info
    previous = prev.up if prev and prev.closed_up else {}
    if previous:
        for r in list(cur.up.values()) + list(cur.broken.values()):
            r['previous_height'] = previous.get(r['code'], {}).get('height')
    paired = bool(previous and prev.reliable and cur.reliable)
    conflicts = set()
    if paired:
        for code, r in cur.up.items():
            if r['height'] != (r['previous_height'] or 0)+1:
                conflicts.add(code)
        if conflicts:
            data['gaps'].append(f'相邻交易日连板高度无法核对 {len(conflicts)} 只')
    elif cur.up:
        data['gaps'].append('相邻交易日涨停梯队不全，晋级待核')
    data['previous_day'] = prev.info['day'] if prev else None
    data['eligible'] = len(previous) if previous and prev.reliable else None
    data['advanced'] = len(cur.up.keys() & previous.keys()) if paired and not conflicts else None
    data['promotion_rate'] = _pct(data['advanced'],data['eligible'])
    result = []
    for h in range(1,8):
        group = [r for r in previous.values() if r['height'] and min(r['height'],7) == h]
        advanced = [cur.up[r['code']] for r in group if r['code'] in cur.up and r['code'] not in conflicts]
        unresolved = [r for r in group if r['code'] in conflicts]
        valid = paired and not unresolved
        eligible = len(group) if data['eligible'] is not None else None
        count = len(advanced) if valid else None
        result.append(dict(label=f'{h}进{h+1}' if h < 7 else '七板及以上再进',
                           from_height=h, to_height=h+1 if h < 7 else None, eligible=eligible,
                           advanced=count, rate=_pct(count,eligible), stocks=_ordered(advanced) if paired else [],
                           missed=_ordered(r for r in group if r['code'] not in cur.up) if paired else [],
                           unverified=_ordered(unresolved)))
    return result


def _phase(cur, prior):
    """Every reference frame strictly precedes the labelled session."""
    reference = [p for p in prior if p['final'] and p['seal_rate'] is not None]
    cur.update(phase='待核',percentile=None,sample_days=len(reference),up_percentile=None,seal_percentile=None)
    if not cur['final'] or cur['seal_rate'] is None:
        cur['phase_reason'] = '待收盘双池核验'
        return
    if len(reference)<MIN_SAMPLE or not prior or reference[-1] is not prior[-1]:
        cur['phase_reason'] = '前一收盘缺失或近20日可比样本不足10日'
        cur['gaps'].append(cur['phase_reason'])
        return

    def rank(key):
        return _pct(sum(1 if p[key] < cur[key] else .5 if p[key] == cur[key] else 0
                        for p in reference),len(reference))

    u, s = rank('limit_up'),rank('seal_rate')
    x = cur['limit_up'] - prior[-1]['limit_up']
    y = round(cur['seal_rate'] - prior[-1]['seal_rate'],2)
    if max(u,s) <= 20:
        phase = '冰点'
    elif min(u,s) >= 80:
        phase = '高潮'
    elif x == y == 0:
        phase = '持平'
    elif min(x,y) >= 0:
        phase = '升温'
    elif max(x,y) <= 0:
        phase = '退潮'
    else:
        phase = '分歧'
    cur.update(phase=phase, percentile=round((u+s)/2,2),up_percentile=u,seal_percentile=s,
               phase_reason=f'涨停较昨 {x:+d} 只，封板率 {y:+.2f} 个百分点')


def _sectors(frames):
    cur = frames[-1]
    if not cur.up:
        return []
    prev = frames[-2] if len(frames)>1 else None
    baseline = prev if prev and prev.sector_known and prev.closed_up else None
    names = set(cur.by_sector)
    if baseline and cur.sector_known:
        names.update(prev.by_sector)
    result = []
    for name in names:
        stocks = cur.by_sector.get(name,[])
        known = bool(cur.sector_known and baseline)
        count = len(stocks)
        before = len(prev.by_sector.get(name,[])) if known else None
        delta = count - before if known else None
        kept = sum(r['code'] in prev.up for r in stocks) if known else None
        series = [len(f.by_sector.get(name,[])) if f.sector_known and (
            f is cur or f.closed_up) else None for f in frames]
        streak = 0
        for n in reversed(series):
            if not n:
                break
            streak += 1
        trend = '待核'
        if known:
            trend = ('新起' if not before else '退潮' if not count else '扩散' if delta>0 else
                     '收缩' if delta<0 else '延续' if kept else '轮换')
        broken = [r for r in cur.broken.values() if r['industry']==name]
        result.append(dict(name=name or '行业未核', count=count, previous=before, delta=delta,
                           streak=streak if cur.sector_known else None, new_count=count-kept if known else None,
                           retained=kept, first=sum(r['height']==1 for r in stocks) if cur.reliable else None,
                           height=max((r['height'] for r in stocks),default=None) if cur.reliable else None,
                           broken=len(broken) if cur.broken and all(r['industry'] for r in cur.broken.values()) else None,
                           trend=trend,history=series,stocks=_ordered(stocks)))
    return sorted(result,key=lambda x:(-x['count'],-(x['height'] or 0),-(x['previous'] or 0),x['name']))


def _result(day,window,days,sessions,as_of):
    frames = [_frame(d,sessions.get(d,({},{})),as_of) for d in days]
    history = []
    promotions = []
    for idx in range(max(0,len(frames)-window),len(frames)):
        cur = frames[idx]
        promotions = _promotions(frames[idx-1] if idx else None,cur)
        _phase(cur.info,[r.info for r in frames[max(0,idx-BASELINE):idx]])
        cur.info['status'] = ('missing' if not cur.up and not cur.broken else
                              'partial' if cur.info['gaps'] or not cur.info['final'] else 'ready')
        history.append(cur.info)
    today = history[-1] if history else None
    current = frames[-1] if frames else None
    gaps = [f"{r['day']} {reason}" for r in history for reason in r['gaps']]
    if len(history) < window:
        gaps.append('交易日历不足' if history else '所选日期不是已确认的交易日')
    if today and not today['final'] and today['status']!='missing':
        gaps.append('所选日未核验双池收盘，仅展示已收件字段')
    stocks = _ordered(current.up.values()) if current else []
    ladder = []
    for h in sorted({r['height'] for r in stocks},key=lambda v:-(v or 0)):
        group = [r for r in stocks if r['height']==h]
        ladder.append(dict(height=h,label='首板' if h==1 else f'{h}板' if h else '高度未核',
                           count=len(group),stocks=group))
    status = 'missing' if not today or today['status']=='missing' else 'partial' if gaps else 'ready'
    # Keep the original trade day on every leader. Missing dates and ties must
    # stay visible when navigating the high-board history.
    leader_history = [
        dict(day=f.info['day'], height=f.info['height'], final=f.info['final'],
             leaders=_ordered(r for r in f.up.values()
                              if f.info['height'] and r['height']==f.info['height']))
        for f in frames[-window:]
    ]
    return dict(day=day,window=window,status=status,updated_at=today['received_at'] if today else None,
                reason=('所选交易日无可核验股池' if today else gaps[0]) if status=='missing' else None,
                gaps=gaps, execution_eligible=False,
                method=METHOD, history=history, today=today,
                leader_history=leader_history,leaders=leader_history[-1]['leaders'] if leader_history else [],
                ladder=ladder,promotions=promotions,sectors=_sectors(frames[-window:]) if frames else [],
                broken_stocks=_ordered(current.broken.values()) if current else [])


async def report(day: str, window: int = 10):
    if window not in WINDOWS:
        raise ValueError('请选择5、10或20个交易日')
    as_of = datetime.now(SH)
    calendar = await stored_calendar()
    days = []
    if day <= as_of.date().isoformat() and session_state(day, calendar)['is_trade_day']:
        # Keep the percentile baseline independent of the visible range and
        # share one local read when the user switches among 5, 10 and 20 days.
        days = sorted({d for d in calendar if d <= day and date.fromisoformat(d).weekday()<5})[-(max(WINDOWS)+BASELINE):]
    sessions = await se._sessions(tuple(days)) if days else {}
    if days:
        sessions = await asyncio.to_thread(_with_archives,days,sessions,as_of,SnapshotStore())
    return await asyncio.to_thread(_result,day,window,days,sessions,as_of)


async def workbench_report(day: str, window: int = 10):
    """The notes provide context for retrospective review only."""
    from app.services.diary_notes import notes
    data = await report(day,window)
    board = [s for level in data['ladder'] for s in level['stocks']]
    return {**data, 'notes': await asyncio.to_thread(notes,day,board)}
