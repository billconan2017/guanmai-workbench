"""Collect a date-bound paper comparison. No execution and no upstream market access."""
import asyncio
from datetime import datetime
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler
from zoneinfo import ZoneInfo

if __package__:
    from .paper_signal_digest import digest, _items, _rows, _text
else:
    from paper_signal_digest import digest, _items, _rows, _text


SH = ZoneInfo('Asia/Shanghai')
ROOT = Path.home()/'.local/share/guanmai'
METRICS = ('daily_pnl', 'daily_pct', 'cumulative_pnl', 'return_pct')
CAPITAL = 10_000
VERDICTS = {'bought':'已买入', 'data_gap':'缺证', 'blocked':'受阻', 'setup':'形态未过',
            'pending':'观察中', 'other':'未入选', 'unknown':'缺证'}


class Incomplete(Exception):
    """Only controlled messages, never raw responses or connection strings."""


def _trace(exc):
    # Identify the failing stage without exposing SQL, request bodies or paths.
    frame = exc.__traceback__
    place = ''
    while frame:
        if frame.tb_frame.f_code.co_filename == __file__:
            place = f" {frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"
        frame = frame.tb_next
    return type(exc).__name__ + place


def require(ok, problem):
    if not ok:
        raise Incomplete(problem)


def money(value):
    require(type(value) in (int, float) and math.isfinite(value), '金额缺失或异常')
    return round(value, 2)


def instant(value, now):
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    t = t.astimezone(SH) if t.tzinfo else t.replace(tzinfo=SH)
    return t if t.date() == now.date() and t <= now else None


def _account(now, data, primary):
    day = now.date().isoformat()
    close = now.hour >= 15
    summary = dict(status='pending', reason='等待当日数据', asof=None, settled=False,
                   equity=None, positions=None, orders=None, **dict.fromkeys(METRICS))
    if primary:
        state = data
        rows = [r for r in _rows(data.get('days')) if r.get('day') == day]
        require(data.get('ready') is True and data.get('quality_day') == day and len(rows) == 1,
                '主账当日记录未就绪')
        row = rows[0]
        require(_items(data.get('rules')).get('initial_cash') == CAPITAL, '主账本金不符')
    else:
        gate = _items(data.get('gate'))
        if gate.get('status') != 'passed':
            summary.update(status='unapproved', reason=_text(gate.get('reason'), '待实测验收'))
            return summary
        state = row = _items(data.get('report'))
        require(data.get('simulation') is True and row.get('day') == day, '择一账未取得当日报告')
        require(row.get('initial_cash') == CAPITAL, '择一本金不符')
    asof = instant(row.get('asof'), now)
    require(asof, '非当日记录或时间异常')
    summary['asof'] = asof.isoformat()
    positions, orders = state.get('positions'), state.get('orders')
    require(isinstance(positions, list) and isinstance(orders, list), '持仓或订单缺失')
    require(len(positions) <= 1 and len(_rows(positions)) == len(positions), '单仓记录异常')
    require(len(_rows(orders)) == len(orders), '订单记录异常')
    summary['orders'] = []
    for item in orders:
        if primary and isinstance(item.get('at'), str) and item['at'][:10] < day:
            continue
        stamp = instant(item.get('at'), now)
        require(stamp and stamp <= asof and item.get('side') in ('buy', 'sell')
                and (primary or item.get('simulation') is True), '订单日期或方向异常')
        require(type(item.get('shares')) is int and item['shares'] > 0 and money(item.get('price')) > 0,
                '订单数量或价格异常')
        summary['orders'].append(dict(code=_text(item.get('code')), name=_text(item.get('name')),
            side=item['side'], at=stamp.strftime('%H:%M:%S'), price=money(item.get('price')),
            shares=item.get('shares'), reason=_text(item.get('reason')), strategy=_text(item.get('strategy'))))
    summary['positions'] = [dict(code=_text(p.get('code')), name=_text(p.get('name')),
        shares=p.get('shares'), buy_day=_text(p.get('buy_day')), mark_at=_text(p.get('mark_at')),
        mark=money(p['mark']) if p.get('mark') is not None else None) for p in positions]
    try:
        require(row.get('stale_codes') == [], '持仓估值缺证或滞后')
        minute = now.strftime('%H:%M')
        if '09:30' <= minute < '11:30' or '13:03' <= minute < '15:00':
            require((now-asof).total_seconds() <= 180, '账户检查已滞后')
        if primary:
            require(_items(data.get('ledger_selfcheck')).get('passed') is True, '主账自检未通过')
            require(row.get('positions') == len(positions), '持仓数量未核平')
            for side in ('buy','sell'):
                n = sum(o['side'] == side for o in summary['orders'])
                require(row.get(side+'s') == n, '当日成交笔数未核平')
        mv = 0
        for p in positions:
            mark = instant(p.get('mark_at'), now)
            price = money(p.get('mark'))
            require(mark and mark <= asof and not p.get('valuation_blocked')
                    and price > 0 and type(p.get('shares')) is int and p['shares'] > 0, '持仓报价异常')
            if not close and ('09:30' <= minute < '11:30' or '13:03' <= minute < '15:00'):
                require((now-mark).total_seconds() <= 180, '持仓报价已滞后')
            if close:
                require(mark.hour >= 15, '缺少当日收盘报价')
                if primary:
                    check = _items(p.get('session_mark'))
                    require(check.get('day') == day and check.get('session') == '15:00'
                            and check.get('price') == price and instant(check.get('quote_at'), now) == mark
                            and instant(check.get('bar_at'), now) == mark.replace(hour=15, minute=0, second=0, microsecond=0),
                            '主账收盘价未与末根五分钟线核平')
            mv += price * p['shares']
        cash, equity = money(row.get('cash')), money(row.get('equity'))
        require(cash >= 0 and equity == money(cash + mv) and money(row.get('market_value')) == money(mv)
                and equity == money(state.get('equity')) and cash == money(state.get('cash')), '现金与权益未核平')
        delta = money(row.get('daily_pnl'))
        opening = money(equity - delta)
        require(opening > 0, '日初权益不可核')
        if close:
            if primary and not positions:
                # session_marks.reconcile deliberately skips an empty book. Verify
                # cash using the actual day's terminal ledger rather than a fake bar.
                require(asof.strftime('%H:%M') >= '14:55' and instant(data.get('last_tick'), now) == asof,
                        '空仓缺少尾盘末次检查')
                summary['reason'] = '空仓收盘独立核平'
            else:
                done = row.get('status') == '收盘估值已核对' if primary else row.get('settled') is True
                require(asof.hour >= 15 and done, '收盘结算未完成')
                summary['reason'] = '收盘已核对'
        else:
            summary['reason'] = '盘中估值'
        summary.update(status='settled' if close else 'live', settled=close, equity=equity,
                       trading='有成交' if summary['orders'] else '无成交',
                       opening_equity=opening, daily_pnl=delta, daily_pct=round(delta / opening * 100, 4),
                       cumulative_pnl=money(equity - CAPITAL), return_pct=round((equity / CAPITAL - 1) * 100, 4))
    except Incomplete as exc:
        summary.update(status='incomplete', reason=str(exc))
    return summary


def account(now, data, primary):
    try:
        return _account(now, data, primary)
    except Incomplete as exc:
        return dict(status='incomplete', reason=str(exc), settled=False, equity=None, asof=None,
                    positions=None, orders=None, **dict.fromkeys(METRICS))


def candidates(day, signals, data):
    if signals is None:
        return None
    row = next((d for d in _rows(data.get('days')) if d.get('day') == day), {})
    decisions = {str(r['signal_id']): r for r in _rows(row.get('decisions')) if r.get('signal_id') is not None}
    orders = {str(o.get('signal_id')): o for o in _rows(data.get('orders'))
              if o.get('side') == 'buy' and str(o.get('at'))[:10] == day}
    output = []
    for item in signals:
        key = str(item['id'])
        choice = decisions.get(key, {})
        outcome = _items(choice.get('decision_outcome'))
        gate = _items(_items(data.get('gates')).get(key))
        buy = orders.get(key)
        reason = outcome.get('reason') or choice.get('reason') or gate.get('reason')
        state = VERDICTS.get(outcome.get('kind'), '待核对')
        if buy:
            state, reason = '已买入', buy.get('reason')
        elif state == '已买入':
            state, reason = '缺证', '未找到当日对应买单'
        output.append(dict(code=_text(item.get('code')), name=_text(item.get('name')),
                           origin=('前晚观察' if item.get('origin') == 'prospective' else '盘中发现'
                                   if item.get('origin') else '待核对'),
                           auction_eligible=item.get('auction_eligible'),
                           state=state, reason=_text(reason, '等待当日判定'),
                           trigger=_text(gate.get('setup_name')) if gate.get('state') == 'confirmed' else None,
                           at=_text((buy or outcome).get('at') or outcome.get('as_of'))))
    return output


def build(now, main, shadow, config, signals, issues=(), auction=None):
    day = now.date().isoformat()
    a, b = account(now, main, True), account(now, shadow, False)
    a['candidates'] = candidates(day, signals, main)
    day_row = next((r for r in _rows(main.get('days')) if r.get('day') == day), {})
    a['decision_note'] = _text(day_row.get('note'))
    a['market_reason'] = _text(_items(day_row.get('market')).get('reason'))
    details = digest(day, config, shadow)
    diff = None
    problems = list(issues)
    for name, value in (('主账户', a), ('择一', b)):
        if value['status'] not in ('settled','live'):
            problems.append(name+' · '+value['reason'])
    if a['daily_pnl'] is not None and b['daily_pnl'] is not None:
        diff = {k: round(b[k] - a[k], 4 if k.endswith('pct') else 2) for k in METRICS}
    if signals is None:
        problems.append('主账候选不可读取')
    return dict(day=day, at=now.isoformat(), status='partial' if problems else 'ready', auction=auction,
                issues=problems, main=a, shadow=b, signals=details, difference=diff)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _get(endpoint):
    client = build_opener(ProxyHandler({}), NoRedirect())
    with client.open('http://127.0.0.1:8899/api/workbench/'+endpoint, timeout=6) as r:
        obj = json.load(r)
    require(isinstance(obj, dict), '本机接口结构错误')
    return obj


async def _signals(day):
    from sqlalchemy import text
    from app.database import engine
    from app.services.dynamic_entry import STRATEGY
    from app.services.selection_funnel import STRATEGY as AUCTION
    async with engine.connect() as conn:
        await conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        await conn.execute(text("SET LOCAL statement_timeout = '4s'"))
        q = text("""SELECT id,code,name,evidence->>'origin' AS origin,
                           evidence->'opening_eligible' AS auction_eligible
                    FROM wb_paper_signals
                    WHERE trade_date=:day AND strategy=:strategy AND created_at<=now()
                    ORDER BY (evidence->>'rank')::int,id""")
        signals = [dict(r) for r in (await conn.execute(q, dict(day=day,strategy=STRATEGY))).mappings()]
        frozen = await conn.scalar(text("""SELECT 1 FROM wb_paper_batches
            WHERE trade_date=:day AND phase='pre' AND created_at<=now()"""), {'day':day})
        # Unavailable is not an empty screened universe. Use original receipt order.
        auction = None
        if frozen:
            rows = (await conn.execute(q, dict(day=day,strategy=AUCTION))).mappings()
            auction = [dict(code=_text(r['code']),name=_text(r['name'])) for r in rows]
        return signals, auction


async def collect():
    from app.services.market_session import stored_calendar, session_state
    now = datetime.now(SH)
    day = now.date().isoformat()
    session = session_state(day, await asyncio.wait_for(stored_calendar(), timeout=8))
    if session['state'] == 'closed':
        return dict(day=day, at=now.isoformat(), status='closed', issues=[])
    require(session['is_trade_day'], '交易日历不可确认')
    issues = []
    try:
        config = _items(json.loads((ROOT/'research/shadow-v1/pilot.json').read_text(encoding='utf-8')))
    except (ValueError, OSError) as exc:
        config = {}
        issues.append('试验配置不可读 '+type(exc).__name__)
    parts = await asyncio.gather(
        asyncio.to_thread(_get, 'simulation-account?day='+day+'&compact=true&active=true'),
        asyncio.to_thread(_get, 'shadow-account?day='+day),
        asyncio.wait_for(_signals(day), timeout=8), return_exceptions=True)
    for i, label in enumerate(('主账','择一','主账候选')):
        if isinstance(parts[i], Exception):
            issues.append(label+'读取失败 '+_trace(parts[i]))
            parts[i] = (None, None) if i == 2 else {}
    end = datetime.now(SH)
    require(end.date()==now.date(), '采样跨日，请重试')
    signals, auction = parts[2]
    if auction is None and end.strftime('%H:%M') >= '09:30':
        issues.append('未见正式竞价批次')
    return build(end, parts[0], parts[1], config, signals, issues, auction)


def save(root, record):
    folder = root / record['day']
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    slot = datetime.fromisoformat(record['at']).strftime('%H%M')
    payload = json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2) + '\n'
    for name in (slot+'.json', 'latest.json'):
        temp = NamedTemporaryFile('w', encoding='utf-8', dir=folder, delete=False)
        try:
            with temp:
                os.fchmod(temp.fileno(), 0o600)
                temp.write(payload)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, folder/name)
        finally:
            Path(temp.name).unlink(missing_ok=True)


async def run():
    if 'GUANMAI_STATE' in os.environ:
        os.environ.setdefault('PG_HOST', str(Path(os.environ['GUANMAI_STATE'])/'socket'))
    from app.database import engine
    try:
        record = await collect()
    except Exception as exc:
        now = datetime.now(SH)
        problem = str(exc) if isinstance(exc, Incomplete) else _trace(exc)
        record = dict(day=now.date().isoformat(), at=now.isoformat(), status='error', issues=[problem])
    finally:
        await engine.dispose()
    if record['status'] != 'closed':
        save(ROOT/'health/paper-compare', record)
    print('paper-compare', record['day'], record['status'], 'issues', len(record['issues']), flush=True)
    if record['status'] == 'error':
        raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(run())
