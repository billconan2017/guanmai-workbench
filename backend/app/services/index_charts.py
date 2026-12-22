"""指数图表数据：日K（index_bars 1d 分片）与当日分时（terminal_evidence 指数分钟）。

网站设置 local_only=True，仅采集程序可进行显式联网补齐。指数代码 6 位（000001/399001/399006/899050）或
带后缀（000001.SH）；对外统一返回 {code, name, period, ...}。
"""
import asyncio
from datetime import datetime, timedelta
import json
from math import isfinite

import pyarrow.parquet as pq

from app.services.data_evidence import SH, quote_time
from app.services import terminal_evidence as te
from app.services.terminal_evidence import INDEX_DIR, index_strip_live

INDEX_NAMES = {'000001': '上证指数', '399001': '深证成指', '399006': '创业板指', '899050': '北证50'}


def _code(value):
    code = str(value or '').split('.')[0].strip()
    return code if len(code) == 6 and code.isdigit() else None


def _num(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if isfinite(n) else None


def _read(path):
    try:
        return pq.ParquetFile(path).read().to_pylist()
    except (OSError, ValueError, Exception):  # noqa: BLE001 — 缺失/损坏分片按无数据处理
        return []


YOUZI_INDEX = {'000001': '1.000001', '399001': '0.399001', '399006': '0.399006', '899050': '0.899050'}
_refresh_lock=asyncio.Lock()


async def remote_daily_bars(code, start_day, end_day):
    """柚子辅助：指数日线（本地 index_bars 只有近几日，长历史走柚子 a0256 ty=指数）。"""
    target = YOUZI_INDEX.get(code)
    if not target:
        return []
    from app.youzi.client import youzi
    try:
        result = await youzi.call('/api_stock_kline_dc/', {
            'codes': target, 'period': '1d', 'start_date': start_day, 'end_date': end_day,
            'adjust': '0', 'ty': '指数'}, method='POST', timeout=45)
    except Exception:  # noqa: BLE001
        return []
    if not result.get('ok'):
        return []
    out = []
    for r in result.get('data') or []:
        identity=str(r.get('股票代码') or r.get('代码') or '').strip()
        if identity and identity not in (target,code):
            continue
        d = str(r.get('日期') or '')[:10]
        o, h, l, c = (_num(r.get(k)) for k in ('开盘', '最高', '最低', '收盘'))
        if not d or None in (o, h, l, c) or c <= 0:
            continue
        out.append({'t': d, 'o': o, 'h': h, 'l': l, 'c': c, 'src': 'youzi',
                    'prev_close': None, 'amount': _num(r.get('成交额')), 'pct': _num(r.get('涨跌幅'))})
    return out


def daily_bars_local(code, limit=120, end_day=None):
    """只读本地 index_bars 1d 分片（近几日）。"""
    code = _code(code)
    if not code or not INDEX_DIR.is_dir():
        return []
    dates = sorted(p.name.split('=', 1)[1] for p in INDEX_DIR.glob('date=*') if p.is_dir())
    if end_day:
        dates = [d for d in dates if d <= end_day]
    dates = dates[-limit:]
    bars = []
    for d in dates:
        rows = _read(INDEX_DIR / ('date=' + d) / f'{code}-1d.parquet')
        pick = next((r for r in rows if str(r.get('code')) == code and str(r.get('frequency')) == '1d'
                     and r.get('date')==d and str(r.get('time')).startswith(d+' ')), None)
        if not pick:
            continue
        stamp=quote_time(pick.get('time'))
        if not stamp or stamp>datetime.now(SH):
            continue
        o, h, l, c = (_num(pick.get(k)) for k in ('open', 'high', 'low', 'close'))
        if None in (o, h, l, c) or c <= 0:
            continue
        bars.append({'t': d, 'o': o, 'h': h, 'l': l, 'c': c, 'src': 'local',
                     'source':pick.get('source') or 'index_bars_1d', 'source_at':stamp.isoformat(),
                     'prev_close': _num(pick.get('previous_close')),
                     'amount': _num(pick.get('amount_yuan'))})
    return bars


def _cached_daily(code):
    from app.services import derive
    if code not in YOUZI_INDEX:
        return []
    try:
        data=json.loads((derive.DERIVED/'index_daily'/f'{code}.json').read_bytes())
        if (data['kind']!='指数' or data['symbol']!=YOUZI_INDEX[code] or data['adjust']!='0'
                or data['verified'] is not True):
            return []
        rows=data['rows']
        if not isinstance(rows,list) or any(b['src']!='youzi' or b.get('code')!=code or
                not _valid_bar(b) for b in rows):
            return []
        return rows
    except (OSError,ValueError,TypeError,KeyError):
        return []


def _valid_bar(b):
    o,h,l,c=(_num(b.get(k)) for k in ('o','h','l','c'))
    return (None not in (o,h,l,c) and 0<l<=min(o,c)<=max(o,c)<=h
            and datetime.strptime(b['t'],'%Y-%m-%d').date().isoformat()==b['t'])


def _archive(code,days,rows):
    """Check the provider's index identity against independent local closing marks."""
    from app.services import derive
    incoming={}
    allowed=set(days)
    seen=datetime.now(SH).isoformat()
    for b in rows:
        if b.get('t') not in allowed or not _valid_bar(b):
            continue
        d=b['t']
        if d in incoming and any(incoming[d][k]!=b[k] for k in ('o','h','l','c')):
            return dict(status='conflict',reason='duplicate')
        incoming[d]=dict(b,code=code,source='youzi_index_daily',cached=True,received_at=seen)
    if not incoming:
        return dict(status='missing',rows=0)
    known={r['t']:r['c'] for r in daily_bars_local(code,limit=120,end_day=days[-1])}
    for d in days[-7:]:
        tape=_read_tape(d).get(code)
        if isinstance(tape,dict) and (_num(tape.get('15:00')) or 0)>0:
            known.setdefault(d,float(tape['15:00']))
    checks={d:abs(known[d]-incoming[d]['c']) for d in known.keys() & incoming.keys()}
    # Relax only insignificant vendor rounding. Equity 000001.SZ may never
    # populate index 1.000001, even if the response omits instrument type.
    if not checks or max(checks.values())>.05:
        return dict(status='conflict',reason='index_close',matches=len(checks),
                    max_diff=max(checks.values(),default=None))
    with derive._lock(f'index_daily_{code}'):
        merged={r['t']:r for r in _cached_daily(code)}
        for d,row in incoming.items():
            merged.setdefault(d,row)
        ordered=[merged[d] for d in sorted(merged)]
        derive._write_json(derive.DERIVED/'index_daily'/f'{code}.json',dict(
            kind='指数',symbol=YOUZI_INDEX[code],adjust='0',verified=True,
            received_at=seen,as_of=ordered[-1]['t'],src_chain=['youzi','api_stock_kline_dc'],
            rows=ordered))
        persisted={r['t'] for r in _cached_daily(code)}
    return dict(status='ready' if allowed<=persisted else 'partial',rows=len(allowed&persisted),
                checked=len(checks),max_diff=round(max(checks.values()),5),
                first=min(persisted,default=None),last=max(persisted,default=None))


async def refresh_daily_cache(day):
    """Collector-only. At most one bounded, serial request per index per run."""
    day=str(day)
    now=datetime.now(SH)
    if day>now.date().isoformat() or (day==now.date().isoformat() and now.hour<15):
        return {'status':'closed'}
    from app.services.market_session import stored_calendar
    days=sorted({d for d in await stored_calendar() if d<=day})[-120:]
    if not days or days[-1]!=day:
        return {'status':'calendar_missing'}
    result={}
    async with _refresh_lock:
        for code in YOUZI_INDEX:
            try:
                existing=await asyncio.to_thread(_cached_daily,code)
                if set(days)<={r['t'] for r in existing}:
                    result[code]=dict(status='ready',rows=len(days),skipped=True)
                    continue
                if result:
                    await asyncio.sleep(.5)
                data=await remote_daily_bars(code,days[0],day)
                result[code]=await asyncio.to_thread(_archive,code,days,data)
            except Exception as exc:
                result[code]=dict(status='error',reason=type(exc).__name__)
    return result


async def daily_bars(code, limit=120, end_day=None, *, local_only=False):
    """指数日K：本地 index_bars 优先，缺失的历史用柚子（a0256 ty=指数）补齐；按日期升序。"""
    code = _code(code)
    if not code:
        return []
    end = end_day or datetime.now(SH).date().isoformat()
    local = await asyncio.to_thread(daily_bars_local,code,limit=limit,end_day=end)
    have = {b['t'] for b in local}
    merged = list(local)
    if len(merged)<limit and code in YOUZI_INDEX:
        for b in await asyncio.to_thread(_cached_daily,code):
            if b['t']<=end and b['t'] not in have:
                merged.append(b)
                have.add(b['t'])
    if not local_only and len(merged) < limit and code in YOUZI_INDEX:
        short = max(1, limit * 2)
        start_dt = datetime.fromisoformat(end) - timedelta(days=int(short * 1.6) + 10)
        remote = await remote_daily_bars(code, start_dt.date().isoformat(), end)
        for b in remote:
            if b['t'] <= end and b['t'] not in have:
                merged.append(b)
                have.add(b['t'])
    merged.sort(key=lambda x: x['t'])
    # 前收补齐：用上一根的收盘
    prev = None
    for b in merged:
        if b.get('prev_close') in (None, 0) and prev:
            b['prev_close'] = prev
        prev = b['c']
    return merged[-limit:]

def five_minute_bars(code, day):
    code = _code(code)
    if not code:
        return []
    rows = _read(INDEX_DIR / ('date=' + day) / f'{code}-5m.parquet')
    out = []
    for r in rows:
        if str(r.get('code')) != code or str(r.get('frequency')) != '5m':
            continue
        t = str(r.get('time') or '')
        if not t.startswith(day+' ') or (r.get('date') and r['date']!=day) or t[:16]>datetime.now(SH).strftime('%Y-%m-%d %H:%M'):
            continue
        o, h, l, c = (_num(r.get(k)) for k in ('open', 'high', 'low', 'close'))
        if None in (o, h, l, c) or c <= 0:
            continue
        out.append({'t': t[11:16], 'o': o, 'h': h, 'l': l, 'c': c,
                    'amount': _num(r.get('amount_yuan')), 'prev_close': _num(r.get('previous_close'))})
    out.sort(key=lambda x: x['t'])
    return out


def _read_tape(day):
    try:
        raw=json.loads(te._live_file(day).read_bytes())
        return raw if isinstance(raw,dict) else {}
    except (ValueError,OSError):
        return {}


def _local_indices(day,prior,clock):
    """Read exact exchange-day index partitions. Never resolve an equity by the bare code."""
    tape=_read_tape(day)
    previous=_read_tape(prior) if prior else {}
    rows=[]
    for code,name in INDEX_NAMES.items():
        raw=te._warehouse_fives(code,day,clock)
        sources=['index_bars_5m'] if raw else []
        current=tape.get(code)
        if isinstance(current,dict):
            marks={k:_num(v) for k,v in current.items() if len(k)==5 and k[2]==':'
                   and k[3:].isdigit() and int(k[3:])<60
                   and ('09:30'<=k<='11:30' or '13:00'<=k<='15:00')
                   and day+' '+k<=clock and (_num(v) or 0)>0}
            if marks:
                sources.append('index_live')
                raw.update(marks)
        if not raw:
            continue
        base=te._prev_close(code,prior) if prior else None
        if base:
            sources.append('index_bars_1d')
        elif isinstance(previous.get(code),dict):
            # BJ50 may lack a daily file. Never approximate a close with the
            # last available intra-day mark or a non-adjacent trading day.
            base=_num(previous[code].get('15:00'))
            if base and base>0:
                sources.append('index_live_prior_15:00')
        if not base or base<=0:
            continue
        last=max(raw)
        points={t:round((v/base-1)*100,4) for t,v in sorted(raw.items())}
        rows.append(dict(day=day,code=code,name=name,at=last,last=raw[last],base=base,prior=prior,
                         points=points,source='+'.join(sources),src_chain=sources,
                         as_of=day+'T'+last+':00+08:00'))
    return rows


async def index_strip_local(day):
    calendar=await te.stored_calendar()
    now=datetime.now(SH)
    if day not in calendar or day>now.date().isoformat():
        return []
    prior=max((d for d in calendar if d<day),default=None)
    return await asyncio.to_thread(_local_indices,day,prior,now.strftime('%Y-%m-%d %H:%M'))


async def intraday(code, day, *, local_only=False):
    """当日分时（涨跌幅点 + 昨收 + 最新价）。优先实时分钟（含新浪兜底），没有再退 5 分钟收盘。"""
    code = _code(code)
    today = datetime.now(SH).date().isoformat()
    base = None
    points = {}
    last = None
    at = None
    prior = None
    sources=[]
    if day == today or day < today:
        try:
            rows = await (index_strip_local(day) if local_only else index_strip_live(day))
        except Exception:  # noqa: BLE001
            rows = []
        hit = next((r for r in rows if str(r.get('code')) == code), None)
        if hit and hit.get('points'):
            points = hit['points']
            last = _num(hit.get('last'))
            at = hit.get('at')
            prior = hit.get('prior')
            base = _num(hit.get('base'))
            sources = hit.get('src_chain') or [hit.get('source') or 'terminal_evidence']
            if not base and last and points:
                pct = points.get(at)
                if pct is not None and pct != -100:
                    base = last / (1 + pct / 100)
    five = await asyncio.to_thread(five_minute_bars,code,day) if not points else []
    if not points and five:
        base = next((b['prev_close'] for b in five if b.get('prev_close')), None)
        for b in five:
            if base:
                points[b['t']] = round((b['c'] / base - 1) * 100, 4)
        last = five[-1]['c']
        at = five[-1]['t']
    return dict(code=code, name=INDEX_NAMES.get(code, code), day=day, base=base, last=last,
                at=at, prior=prior, points=points, five_minute=five,
                source='terminal_evidence' if points and not five else ('index_bars_5m' if five else None),
                src_chain=sources or (['index_bars_5m'] if five else []),
                as_of=day+'T'+at+':00+08:00' if at else None)


async def chart(code, period, day=None, limit=120, *, local_only=False):
    code = _code(code)
    if not code:
        return dict(code=code, status='missing', reason='指数代码需为六位数字',as_of=None,src_chain=[])
    day = day or datetime.now(SH).date().isoformat()
    if day > datetime.now(SH).date().isoformat():
        return dict(code=code, status='missing', reason='不能读取未来交易日',as_of=None,src_chain=[])
    if period == 'day':
        bars = await daily_bars(code, limit=limit, end_day=day, local_only=local_only)
        local_n = sum(1 for b in bars if b.get('src') == 'local' or b.get('cached'))
        remote_n = len(bars) - local_n
        sources = list(dict.fromkeys('index_bars_1d' if b.get('src')=='local' else 'youzi' for b in bars))
        return dict(code=code, name=INDEX_NAMES.get(code, code), period='day', day=day,
                    status='ready' if bars else 'missing', bars=bars,
                    local_count=local_n, remote_count=remote_n, sources=sources,
                    through_day=bars[-1]['t'] if bars else None,
                    as_of=(bars[-1].get('source_at') or bars[-1]['t']) if bars else None,
                    src_chain=list(dict.fromkeys(b.get('source') or b['src'] for b in bars)),
                    reason=None if bars else ('本地指数日线未收录' if local_only else '本地指数日线仓库与柚子指数日线都没有该指数'))
    body = await intraday(code, day, local_only=local_only)
    return dict(body, period='trend', status='ready' if body.get('points') else 'missing',
                reason=None if body.get('points') else '当日该指数没有分钟点位')
