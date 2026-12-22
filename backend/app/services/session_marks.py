"""Reconcile open-position marks at the A-share session boundaries, without execution."""
import json
from datetime import datetime
from sqlalchemy import text
from app.database import engine
from app.liangmai.parsing import number, records, snapshot_records
from app.services.data_evidence import SH, quote_time
from app.services.market_session import stored_calendar


def session_end(now):
    if now.weekday() >= 5:
        return None
    hm = now.strftime('%H:%M')
    if '11:30' <= hm < '13:00':
        return '11:30'
    if '15:00' <= hm < '23:00':
        return '15:00'
    return None


def verify(target, now, quote, bars):
    end = quote_time(target)
    stamp = quote_time(quote.get('t'))
    if not stamp or not end <= stamp <= now or stamp.date() != end.date():
        return {'reason': '缺少本场结束后的同日报价'}
    price = number(quote.get('p'))
    bar = next((b for b in bars if quote_time(b.get('t')) == end), {})
    o,h,l,c = [number(bar.get(k)) for k in ('o','h','l','c')]
    if None in (o,h,l,c) or not 0 < l <= min(o,c) <= max(o,c) <= h or (number(bar.get('v')) or 0) <= 0:
        return {'reason': '末根五分钟线缺失或价量异常'}
    if price != c or (number(quote.get('v')) or 0) <= 0:
        return {'reason': '报价与末根五分钟线未通过交叉核验'}
    return {'price': price, 'quote_at': stamp.isoformat(), 'bar_at': end.isoformat()}


def apply_marks(state, daily, results, now, slot):
    day = now.date().isoformat()
    held = [p for p in state['positions'] if not p.get('closed_at')]
    stale = []
    for p in held:
        item = results[p['id']]
        if p.get('valuation_blocked'):
            item = {'reason': p['valuation_blocked']}
        previous = quote_time(p.get('mark_at'))
        if 'price' in item and previous and previous > quote_time(item['quote_at']):
            item = {'reason': '已有更新报价，保留原估值'}
        if 'price' in item:
            p.update(mark=item['price'], mark_at=item['quote_at'])
        else:
            stale.append(p['code'])
        if item is not p.get('session_mark'):
            p['session_mark'] = dict(item, session=slot, day=day, checked_at=now.isoformat())
    mv = round(sum(p['mark'] * p['shares'] for p in held), 2)
    equity = round(state['cash'] + mv, 2)
    opening = state.get('opening_equity') if state.get('open_day') == day else None
    daily.update(day=day, asof=now.isoformat(), cash=state['cash'], market_value=mv, equity=equity,
                 positions=len(held), daily_pnl=round(equity-opening,2) if opening is not None else None,
                 return_pct=round((equity/state['rules']['initial_cash']-1)*100,3), stale_codes=stale,
                 status=('午间' if slot=='11:30' else '收盘') + ('估值待核验' if stale else '估值已核对'))
    daily.setdefault('valuation_checks', {})[slot] = {p['code']: p['session_mark'] for p in held}
    return not stale


async def reconcile(now, slot):
    from app.services import workbench as wb
    day = now.date().isoformat()
    calendar = await stored_calendar()
    if not any(d.startswith(day[:4]) for d in calendar):
        return False
    if session_end(now) != slot or day not in calendar:
        return True
    async with engine.connect() as guard:
        if not (await guard.execute(text('SELECT pg_try_advisory_lock(889910000)'))).scalar():
            return False
        try:
            async with engine.begin() as conn:
                state = (await conn.execute(text('SELECT state FROM wb_sim_account WHERE id=1 FOR UPDATE'))).scalar()
                held = [p for p in (state or {}).get('positions', []) if not p.get('closed_at')]
                if not held:
                    return True
                results = {p['id']:p['session_mark'] for p in held if p.get('session_mark',{}).get('day')==day
                           and p['session_mark'].get('session')==slot and 'price' in p['session_mark']}
                pending = [p for p in held if p['id'] not in results]
                if not pending:
                    return True
                target = f'{day} {slot}:00'
                # Prefer the locally captured full-market quote if it covers the session end.
                snapshot = (await conn.execute(text("SELECT payload FROM wb_evidence WHERE api='market_snapshot_all' AND trade_date=:d AND status IN ('ready','local')"),{'d':day})).scalar()
                quotes = {q['code']:q for q in snapshot_records(snapshot)}
                missing = [p['code'] for p in pending if not quotes.get(p['code']) or
                           not (quote_time(quotes[p['code']].get('t')) and quote_time(target)<=quote_time(quotes[p['code']]['t'])<=now)]
                if missing:
                    resp = await wb.liangmai.call('market_quote_multi',{'stock_codes':','.join(missing)},ttl=10)
                    quotes.update({q['code']:q for q in snapshot_records(resp.get('data')) if q['code'] in missing})
                for p in pending:
                    compact = day.replace('-','')
                    resp = await wb.liangmai.call('kline_history',dict(full_code=p['code'],interval='5',cq='n',
                        st=compact+('112000' if slot=='11:30' else '145000'),et=compact+slot.replace(':','')+'00',lt=5),ttl=30)
                    bars = records(resp.get('data')) if resp.get('ok') else []
                    quote = quotes.get(p['code'], {})
                    result = verify(target, now, quote, bars)
                    previous = quote_time(p.get('mark_at'))
                    if previous and previous.date() < now.date():
                        yc = number(quote.get('yc'))
                        if previous.strftime('%H:%M')<'15:00' or yc is None or abs(yc-p['mark'])>.02:
                            result = {'reason':'跨日基准未经核验，保留原估值'}
                    results[p['id']] = result
                checked = datetime.now(SH)
                if session_end(checked)!=slot or checked.date()!=now.date():
                    return False
                daily = (await conn.execute(text('SELECT payload FROM wb_sim_days WHERE day=:d FOR UPDATE'),{'d':day})).scalar() or {}
                ok = apply_marks(state,daily,results,checked,slot)
                await conn.execute(text('UPDATE wb_sim_account SET state=CAST(:s AS JSONB),updated_at=now() WHERE id=1'),{'s':json.dumps(state)})
                await conn.execute(text('INSERT INTO wb_sim_days(day,payload) VALUES(:d,CAST(:p AS JSONB)) ON CONFLICT(day) DO UPDATE SET payload=excluded.payload,updated_at=now()'),{'d':day,'p':json.dumps(daily)})
                return ok
        finally:
            await guard.execute(text('SELECT pg_advisory_unlock(889910000)'))
