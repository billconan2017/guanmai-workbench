"""Date-checked live evidence, including the vendor's instrument limit fields."""
import asyncio
import logging
from collections import OrderedDict
from datetime import datetime
import re
import time

import httpx
from app.liangmai.parsing import records, number, source_date, snapshot_records
from app.services.data_evidence import SH, quote_time


def instrument_limits(data, quote, code, day, now):
    row = data if isinstance(data, dict) and 'up' in data else next(iter(records(data)), {})
    stamp = quote_time(quote.get('t'))
    upper, lower, base = (number(row.get(k)) for k in ('up', 'dp', 'pc'))
    if str(row.get('ii', '')).split('.')[0] != code or not stamp or stamp.date().isoformat() != day:
        return []
    if not 0 <= (now-stamp).total_seconds() <= 120 or number(row.get('is')) is None or number(row['is']) > 0:
        return []
    if None in (upper, lower, base) or not 0 < lower < base < upper:
        return []
    if base != number(quote.get('yc')):
        return []
    proof = dict(t=day,h=upper,l=lower,source='basic_stock_instrument',quote_at=quote['t'],observed_at=now.isoformat())
    listing = source_date(row.get('od'))
    if listing and listing <= day and number(row.get('pk')) == .01:
        proof.update(listing_date=listing, base=base)
    return [proof]


def ordinary_identity(data, quote, code, day, now, ev):
    """Confirm the security's identity, listing age and an active same-day quote."""
    row=data if isinstance(data,dict) and 'ii' in data else next(iter(records(data)),{})
    stamp=quote_time(quote.get('t'));listing=source_date(row.get('od'))
    if day!=now.date().isoformat() or str(row.get('ii','')).split('.')[0]!=code or not listing:
        return None
    if not stamp or stamp.date()!=now.date() or not 0<=(now-stamp).total_seconds()<=120:
        return None
    if number(row.get('is')) is None or number(row['is'])>0 or number(row.get('pk'))!=.01:
        return None
    cal=[source_date(x) for x in ev.get('basic_trade_calendar',{}).get('payload',[]) or []]
    # Require six observed exchange sessions after listing, including the target day.
    if len({d for d in cal if d and listing<=d<=day})<6:return None
    identity=ev.get('basic_stock_list',{});fetched=quote_time(identity.get('fetched_at'))
    if identity.get('status')!='ready' or not fetched or fetched.date()!=now.date() or fetched>now:return None
    names=[r.get('mc') or r.get('name') for r in records(identity.get('payload')) if str(r.get('dm') or r.get('code') or '').split('.')[0]==code]
    if len(set(names))!=1 or not names[0] or names[0]!=row.get('name'):return None
    if any((number(quote.get(k)) or 0)<=0 for k in ('p','o','h','l','v','yc')):return None
    pct=number(quote.get('pc'))
    if pct is None or abs((number(quote['p'])/number(quote['yc'])-1)*100-pct)>.05:return None
    return dict(name=names[0],listing=listing)


def pool_limit_checks(code, ev, now):
    matches=[]
    for key in ('stockpool_strong','stockpool_broken_board','stockpool_limit_up'):
        item=ev.get(key,{});fetched=quote_time(item.get('fetched_at'))
        if item.get('status')!='ready' or not fetched or fetched.date()!=now.date() or not 0<=(now-fetched).total_seconds()<=600:continue
        for r in records(item.get('payload')):
            if str(r.get('dm') or r.get('code') or '').split('.')[0]!=code:continue
            upper=number(r.get('ztp',r.get('Ztp')))
            if upper and upper>0:matches.append(dict(api=key,upper=upper,observed_at=fetched.isoformat()))
    return matches


def corroborated_limits(data, quote, code, day, now, ev):
    from app.services.limit_calculation import reference_limits
    identity = ordinary_identity(data, quote, code, day, now, ev)
    if not identity:
        return []
    matches=pool_limit_checks(code,ev,now)
    if not matches or len({m['upper'] for m in matches})!=1:return []
    ref=reference_limits(code,identity['name'],quote,day,matches[0]['upper'])
    if ref['status']!='calculated':return []
    return [dict(t=day,h=ref['upper'],l=ref['lower'],source='rule_crosschecked_pool',
                 quote_at=quote['t'],observed_at=now.isoformat(),base=ref['base'],rate_pct=ref['rate_pct'],
                 listing_date=identity['listing'],pool_checks=matches,rule='ordinary-a-2026',execution_eligible=True)]


_public_cache = OrderedDict()
_public_lock = asyncio.Lock()


async def public_limit_quote(code):
    """One public symbol only, at most once per minute per held security."""
    if not re.fullmatch(r'(?:60[0135]|00[0123]|30[01]|688)\d{3}', code):
        return ''
    symbol = ('sh' if code.startswith('6') else 'sz') + code
    async with _public_lock:
        cached = _public_cache.get(symbol)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as client:
                response = await client.get('https://qt.gtimg.cn/q=' + symbol)
                response.raise_for_status()
                raw = response.content.decode('gb18030') if len(response.content) < 4096 else ''
        except (httpx.HTTPError, UnicodeError):
            raw = ''
        _public_cache[symbol] = (time.monotonic(), raw)
        _public_cache.move_to_end(symbol)
        if len(_public_cache) > 32:
            _public_cache.popitem(last=False)
        return raw


def held_public_limits(raw, identity, quote, code, day, now):
    from app.services.limit_calculation import reference_limits
    symbol = ('sh' if code.startswith('6') else 'sz') + code
    prefix = f'v_{symbol}="'
    raw = raw.strip()
    if not raw.startswith(prefix) or not raw.endswith('";'):
        return []
    f = raw[len(prefix):-2].split('~')
    if (len(f) < 49 or f[2] != code or f[1] != identity['name']
            or str(quote.get('code') or quote.get('dm','')).split('.')[0] != code
            or not re.fullmatch(r'\d{14}', f[30])):
        return []
    stamp = quote_time(f[30])
    lm_stamp = quote_time(quote.get('t'))
    if day != now.date().isoformat() or not stamp or not lm_stamp:
        return []
    if any(t.date() != now.date() or not 0 <= (now-t).total_seconds() <= 120
           for t in (stamp,lm_stamp)):
        return []
    price,base,opening,volume,high,low,upper,lower = [number(f[i]) for i in (3,4,5,6,33,34,47,48)]
    if any(v is None or v <= 0 for v in (price,base,opening,volume,high,low,upper,lower)):
        return []
    if not lower <= low <= min(price,opening) <= max(price,opening) <= high <= upper:
        return []
    if not lower < base < upper or base != number(quote.get('yc')) or opening != number(quote.get('o')):
        return []
    ref = reference_limits(code,identity['name'],quote,day,upper)
    if ref['status'] != 'calculated' or ref['lower'] != lower:
        return []
    return [dict(t=day,h=upper,l=lower,base=base,source='tencent_quote_crosschecked',
                 public_at=stamp.isoformat(),quote_at=quote['t'],observed_at=now.isoformat(),
                 listing_date=identity['listing'],exit_only=True)]


async def minutes(code, day, now):
    from app.services import workbench as wb
    compact=day.replace('-','')
    r=await wb.liangmai.call('kline_history',dict(full_code=code,interval='5',cq='n',st=compact+'093000',et=now.strftime('%Y%m%d%H%M%S'),lt=48),ttl=15)
    rows=records(r.get('data')) if r.get('ok') else []
    if not any(str(x.get('t'))==day+' 09:35:00' for x in rows):
        latest=await wb.liangmai.call('kline_history',dict(full_code=code,interval='5',cq='n',st=compact+'093000',et=now.strftime('%Y%m%d%H%M%S'),lt=60),ttl=15)
        if latest.get('ok'):
            merged={str(b.get('t')):b for b in rows+records(latest.get('data'))}
            rows=[b for t,b in sorted(merged.items()) if source_date(t)==day and quote_time(t) is not None and quote_time(t)<=now]
    await wb.save_evidence('paper_live_minute:'+code,day,{'ok':bool(rows),'data':rows})
    return rows


async def morning_minutes(code, day, now):
    """A stable completed-bar boundary permits caching across minute account ticks."""
    from app.services import workbench as wb
    end=now.replace(minute=now.minute//5*5,second=0,microsecond=0)
    if end.strftime('%H:%M')<'09:35':return []
    r=await wb.liangmai.call('kline_history',dict(full_code=code,interval='5',cq='n',st=day.replace('-','')+'093000',et=end.strftime('%Y%m%d%H%M%S'),lt=30),ttl=45)
    rows=records(r.get('data')) if r.get('ok') else []
    await wb.save_evidence('paper_morning_minute:'+code,day,{'ok':bool(rows),'data':rows})
    return rows


async def _remote_limits(code, day, now, quote, held_fallback):
    from app.services import workbench as wb
    from app.services.exit_limits import LimitConflict, _same_code, check_remote
    # Never create a new book receipt for a retrospective/09:40 observation.
    prospective = not held_fallback and quote is not None and day==now.date().isoformat()
    compact=day.replace('-','')
    r=await wb.liangmai.call('kline_stop_price_history',dict(full_code=code,st=compact,et=compact,lt=5),ttl=60)
    if (held_fallback or prospective) and r.get('ok'):
        dated = [b for b in records(r.get('data')) if source_date(b.get('t')) == day]
        check_remote(dated, code, day, now, quote or {})
    rows=[b for b in records(r.get('data')) if source_date(b.get('t'))==day and (number(b.get('h')) or 0)>(number(b.get('l')) or 0)>0] if r.get('ok') else []
    if not rows and day==now.date().isoformat():
        if quote is None:
            q=await wb.liangmai.call('market_quote_multi',{'stock_codes':code},ttl=15)
            matches=[item for item in snapshot_records(q.get('data')) if _same_code(item,code)]
            if not q.get('ok') or len(matches)!=1:
                return []
            quote=matches[0]
        instrument=await wb.liangmai.call('basic_stock_instrument',{'full_code':code},ttl=60)
        if instrument.get('ok'):
            if held_fallback or prospective:
                data = instrument.get('data')
                row = data if isinstance(data, dict) and 'ii' in data else next(iter(records(data)), {})
                if (row.get('ii') and not _same_code(row,code)) or (number(row.get('is')) or 0) > 0:
                    raise LimitConflict('instrument mismatch or suspended')
            rows=instrument_limits(instrument.get('data'),quote,code,day,now)
            if not rows:
                ev=await wb.evidence(day)
                rows=corroborated_limits(instrument.get('data'),quote,code,day,now,ev)
                if not rows and (held_fallback or prospective):
                    identity=ordinary_identity(instrument.get('data'),quote,code,day,now,ev)
                    if identity and not pool_limit_checks(code,ev,now):
                        if held_fallback:
                            raw=await public_limit_quote(code)
                            rows=held_public_limits(raw,identity,quote,code,day,datetime.now(SH))
                        else:
                            from app.services import entry_limits
                            rows=await entry_limits.lookup(code,day,identity,quote)
    return rows


async def limits(code, day, now, quote=None, *, held_fallback=False, exit_context=None):
    from app.services import workbench as wb
    from app.services import exit_limits
    from app.services import entry_preflight
    if quote is not None and not held_fallback and entry_preflight.enabled():
        # Daily bands are prepared out of process. No vendor wait or price
        # substitution in a prospective decision. Recheck after all awaits.
        rows = await asyncio.to_thread(entry_preflight.local_entry,code,day,now,quote)
        if rows:
            await wb.save_evidence('paper_live_limits:'+code, day, {'ok':True,'data':rows,'_local':True})
        return rows
    log = logging.getLogger(__name__)
    backup = []
    conflict = False
    if held_fallback and exit_context and quote:
        try:
            backup = await asyncio.wait_for(
                exit_limits.lookup(code, day, now, quote, exit_context), timeout=1.5)
        except exit_limits.LimitConflict as exc:
            conflict = True
            log.warning('Exit limits rejected %s %s: %s', day, code, exc)
        except Exception as exc:
            # An unavailable mount or DB must not disable the normal provider.
            log.warning('Local exit limit lookup failed %s %s: %s', day, code, type(exc).__name__)
    try:
        rows = []
        if not conflict:
            remote = _remote_limits(code, day, now, quote, held_fallback)
            rows = await asyncio.wait_for(remote, timeout=4) if backup else await remote
    except exit_limits.LimitConflict as exc:
        log.warning('Remote exit limits rejected %s %s: %s', day, code, exc)
        conflict = True
        rows = []
    except Exception as exc:
        if not held_fallback or not exit_context:
            raise
        log.warning('Remote exit limit lookup failed %s %s: %s', day, code, type(exc).__name__)
        rows = []
    local = False
    if backup and not conflict:
        proof = backup[0]
        if rows and any((number(r.get('l')), number(r.get('h'))) != (proof['l'], proof['h'])
                        for r in rows):
            log.warning('Remote and local exit limits disagree %s %s', day, code)
            rows = []
        elif not rows:
            local = True
            rows = backup
            log.info('Using %s for paper exit only %s %s', proof['source'], day, code)
    await wb.save_evidence('paper_live_limits:'+code,day,{'ok':bool(rows),'data':rows,'_local':local})
    return rows
