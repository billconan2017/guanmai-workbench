"""Consume the existing Liangmai gateway's validated, unadjusted 1m receipts."""
from app.services.merge_sources import candle

# A quote, a cumulative counter or a 5m bar is not a native minute.
SOURCES = {'kline_vip_history','kline_history','market_bj_kline'}


def normalized(code,day,rows,received):
    for r in rows:
        source=r.get('source_api') or r.get('source')
        ts=r.get('minute') or r.get('time')
        if (source not in SOURCES or r.get('frequency','1m')!='1m'
                or r.get('code',code)!=code or str(ts)[:10]!=day
                or r.get('adjust','n')!='n' or str(ts)[11:16]=='09:30'):
            continue
        yield candle(symbol=code, ts=ts, fetched_at=received, src='liangmai', source=source,
                     open=r['open'], high=r['high'], low=r['low'],
                     close=r.get('price',r.get('close')), volume_lots=r.get('volume_lots'),
                     amount_yuan=r.get('amount',r.get('amount_yuan')))
