"""Read-only valuation and date-scoped limits for isolated research positions."""
import asyncio
import logging
from datetime import datetime

from app.liangmai.client import liangmai
from app.liangmai.parsing import number, records, snapshot_records
from app.services import exit_limits, live_inputs, market_feed, paper_account, session_marks
from app.services.data_evidence import SH, quote_time
from app.shadow.feed_pool import ordinary
from app.shadow.ledger import held_codes

LOG = logging.getLogger(__name__)


def usable(q, code, seen, now, closing):
    t = quote_time(q.get('t'))
    if not (t and seen and t.date() == now.date() and t <= seen <= now
            and exit_limits._same_code(q,code) and number(q.get('sf',0)) == 0):
        return False
    if closing:
        return t.strftime('%H:%M') == '15:00'
    return paper_account.fresh(q, now)


async def band(position, q, now, cache):
    code = position['code']
    day = now.date().isoformat()
    previously = cache.get(code)
    if previously:
        if previously['t'] == day and previously['base'] == number(q.get('yc')):
            return [previously]
        return []
    try:
        items = await asyncio.wait_for(live_inputs._remote_limits(code, day, now, q, True), 5)
    except exit_limits.LimitConflict:
        return []
    except Exception as exc:
        LOG.warning('Shadow limit lookup %s failed (%s)',code,type(exc).__name__)
        items = []
    ref = exit_limits.reference_limits(code, position['name'], q, day)
    if ref.get('status') != 'calculated' or not ordinary(code,position['name']):
        return []
    if not items:
        # Only an actual bilateral file for this session can replace a failed provider.
        items = await asyncio.to_thread(exit_limits.daily_file,code,day,now)
    if not items:
        return []
    try:
        exit_limits.check_remote(items, code, day, datetime.now(SH), q)
    except exit_limits.LimitConflict:
        return []
    row = items[0]
    if (number(row.get('h')),number(row.get('l'))) != (ref['upper'],ref['lower']):
        return []
    cache[code] = dict(t=day,code=code,base=ref['base'],h=ref['upper'],l=ref['lower'],
                       source=row.get('source','kline_stop_price_history'),
                       verified_at=datetime.now(SH).isoformat(),exit_only=True)
    return [cache[code]]


async def packets(state, cache, closing):
    if not held_codes(state):
        return {}
    positions = {p['code']:p for book in (state,state.get('observer')) if book for p in book['positions']}
    now = datetime.now(SH)
    day = now.date().isoformat()
    snapshot = await market_feed.latest(day)
    quotes = {}
    def use(rows, received):
        for code in positions.keys()-quotes.keys():
            matches = [r for r in rows if r['code']==code]
            if len(matches)==1 and usable(matches[0],code,received,datetime.now(SH),closing):
                quotes[code] = (matches[0],received)
    if snapshot.get('status') in ('ready','local'):
        use(snapshot_records(snapshot.get('payload')),quote_time(snapshot.get('fetched_at')))
    missing = positions.keys()-quotes.keys()
    if missing:
        response = await asyncio.wait_for(liangmai.call(
            'market_quote_multi',dict(stock_codes=','.join(sorted(missing))),ttl=10),6)
        if response.get('ok'):
            use(snapshot_records(response.get('data')),datetime.now(SH))
    out = {}
    for code,(quote,received) in quotes.items():
        position = positions[code]
        if closing:
            compact=day.replace('-','')
            raw=await asyncio.wait_for(liangmai.call('kline_history', dict(
                full_code=code,interval='5',cq='n',st=compact+'145000',et=compact+'150000',lt=4),ttl=30),6)
            if not raw.get('ok') or 'price' not in session_marks.verify(
                    day+' 15:00:00',datetime.now(SH),quote,records(raw.get('data'))):
                continue
        limits=[]
        if not closing and paper_account.sellable_shares(position,day):
            limits=await band(position,quote,datetime.now(SH),cache)
        out[code]=dict(quote=quote,received_at=received.isoformat(),limits=limits)
    return out
