"""Pure Liangmai field and unit mapping. No I/O or wall-clock dependencies."""
from datetime import time
from app.liangmai.bar_units import verified_lots
from .models import BarBatch
from .validation import validate_session


def normalize_liangmai_session(code, date, result, *, now):
    session = next((s for s in result['days'] if s['day']==date), {})
    frequency = str(session.get('interval', 1))+'m'
    # Source pc on a minute candle can mean the prior minute's close.
    # Only the independently verified session baseline is a daily previous close.
    rows = [dict(code=code, date=date, time=f"{date} {b['time']}:00",
                 frequency=frequency, source=b.get('source') or session['source'],
                 open=b['o'], high=b['h'], low=b['l'], close=b['c'],
                 previous_close=session.get('previous_close'),
                 volume_lots=b['v'] if session.get('volume_unit')=='手' else None,
                 amount_yuan=b['a'] if session.get('amount_unit')=='元' else None)
            for b in session.get('items', ())]
    batch = validate_session(code, date, frequency, rows, now=now, status=result.get('status'))
    if result.get('requested_session')=='closed':
        batch.quality.update(expected=0, missing_times=[], status='closed', stale=False)
    elif result.get('status')=='calendar_unknown':
        batch.quality.update(expected=None, missing_times=[], status='calendar_unknown')
    return batch



def normalize_liangmai_daily(code, start, end, checked, completed, *, now, source):
    rows = []
    warnings = [f'{kind}:{d}' for kind in ('invalid_dates','conflict_dates')
                for d in checked[kind]]
    for b in checked['items']:
        day = b['t']
        if not start<=day<=end or day in checked['suspended'] or (day==now.date().isoformat() and now.time()<time(15)):
            continue
        lots = verified_lots([b])
        if not lots and b['v']:
            warnings.append('unverified_volume:'+day)
        rows.append(dict(code=code, date=day, time=day+' 15:00:00', frequency='1d', source=source,
                         open=b['o'], high=b['h'], low=b['l'], close=b['c'],
                         previous_close=b['pc'] if b['pc'] and b['pc']>0 else None,
                         volume_lots=b['v'] if lots or b['v']==0 else None, amount_yuan=b['a'],
                         cumulative_volume_lots=b['v'] if lots or b['v']==0 else None,
                         cumulative_amount_yuan=b['a'], avg_price=round(b['a']/(b['v']*100),4) if lots else None))
    quality = dict(expected=len(completed) if completed else None, observed=len(rows),
                   missing_times=checked['missing'], warnings=warnings, as_of=rows[-1]['time'] if rows else None,
                   observed_at=now.isoformat(), stale=False, amount_mode='increment', timezone='Asia/Shanghai',
                   status=checked['status'], suspended=checked['suspended'])
    return BarBatch(code, '1d', rows, quality)
