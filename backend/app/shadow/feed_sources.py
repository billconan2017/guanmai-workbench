"""Point-in-time shadow inputs. Only SELECTs and bounded calls through the shared gateway."""
import asyncio
from datetime import datetime, timedelta
import json
import re

from sqlalchemy import text

from app.database import engine
from app.liangmai.bar_units import verified_lots
from app.liangmai.client import liangmai
from app.liangmai.parsing import records, number
from app.services import quote_calibrate
from app.services.data_evidence import quote_time, SH
from app.shadow.feed_rules import cut

SPAN = timedelta(seconds=55)


def clock():
    return datetime.now(SH)


async def breadth(t, now):
    # One native source batch. HHMMSS batch labels are not globally unique.
    async with engine.connect() as c:
        r=(await c.execute(text("""
        WITH samples AS (
          SELECT DISTINCT ON (batch_id,observed_at,code)
                 batch_id,code,observed_at,source_at,price,prev_close
          FROM wb_market_minute
          WHERE trade_date=:d AND minute BETWEEN :lo AND :t AND quality='ok'
            AND source_at>:lo AND source_at<=:t AND observed_at>=source_at AND observed_at<=:until
            AND code~'^(00|30|60|68)[0-9]{4}$' AND price>0 AND prev_close>0 AND batch_id IS NOT NULL
          ORDER BY batch_id,observed_at,code,source_at DESC)
        SELECT batch_id,count(*) n,count(*) FILTER (WHERE price>prev_close) up,
               min(source_at) first_at,max(source_at) last_at,observed_at
        FROM samples GROUP BY batch_id,observed_at
        ORDER BY (count(*)>=4500) DESC,max(source_at) DESC,count(*) DESC,observed_at DESC LIMIT 1
        """),dict(d=t.date(),lo=t-timedelta(minutes=1),t=t,until=min(now,t+SPAN)))).mappings().first()
    if not r:
        return dict(ok=False, asof=t.isoformat(), reason='当时未收到市场截面')
    return dict(ok=r['n']>=4500,n=r['n'],up=r['up'],batch=r['batch_id'],
                pct=100*r['up']/r['n'],asof=t.isoformat(),first=quote_time(r['first_at']).isoformat(),
                last=quote_time(r['last_at']).isoformat(),observed=quote_time(r['observed_at']).isoformat())


def _receipt_slice(t, at, receipt, verified, peers):
    """Rebuild a single unblended cut. The request clock cannot date a quote."""
    from app.services.market_minute_store import snapshot_rows, youzi_rows
    observed = quote_time(receipt['fetched_at'])
    start = t - timedelta(minutes=1)
    if not observed or not start < observed <= at <= t+SPAN or at < t:
        return None
    data = json.loads(receipt['packet'])
    if receipt['api']=='market_snapshot_youzi' and isinstance(data, list):
        rows = youzi_rows(t.date(), data, observed, at)
    elif receipt['api']=='market_snapshot_all':
        rows = snapshot_rows(t.date(), data, observed)
    else:
        return None
    samples = {}
    for r in rows:
        code, stamp = r['code'], quote_time(r['source_at'])
        if (not re.fullmatch(r'(?:00|30|60|68)[0-9]{4}',code)
                or not start < stamp <= t or r['quality']!='ok' or not r['prev_close']
                or (receipt['api']=='market_snapshot_all' and (code, stamp) not in verified)):
            continue
        if code not in samples or stamp > samples[code][0]:
            samples[code] = (stamp, r['price'], r['prev_close'])
    n = len(samples)
    if n < 4500:
        return None
    up = sum(p>base for _,p,base in samples.values())
    times = [s[0] for s in samples.values()]
    changes = {k:round((p/base-1)*100,4) for k,(_,p,base) in samples.items() if k in peers}
    return dict(ok=True, n=n, up=up, pct=100*up/n, batch=f"receipt:{receipt['id']}",
                receipt_api=receipt['api'], asof=t.isoformat(), observed=observed.isoformat(),
                first=min(times).isoformat(), last=max(times).isoformat(), peer_changes=changes)


async def observation_breadth(t, at, peers):
    """Observation only. Per-symbol minute upserts can split a verified market batch."""
    if not t <= at <= t+SPAN:
        return None
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""
            SELECT e.id,e.api,e.fetched_at,CAST(e.payload AS text) AS packet
            FROM wb_evidence_history e
            WHERE e.trade_date=:day AND e.status='ready' AND e.row_count>=4500
              AND e.api IN ('market_snapshot_all','market_snapshot_youzi')
              AND e.fetched_at>:start AND e.fetched_at<=:at
            ORDER BY e.fetched_at DESC,e.id DESC
        """),dict(day=t.date().isoformat(), start=t-timedelta(minutes=1), at=at))).mappings().all()
        for receipt in rows:
            verified=set()
            if receipt['api']=='market_snapshot_all':
                verified=set((await conn.execute(text("""
                    SELECT code,source_at FROM wb_feed_observation
                    WHERE evidence_id=:id AND quality='ok' AND source_at>:start AND source_at<=:end
                """),dict(id=receipt['id'], start=t-timedelta(minutes=1), end=t))).all())
                if len(verified)<4500:
                    continue
            result=await asyncio.to_thread(_receipt_slice,t,at,receipt,verified,peers)
            if result:
                return result
    return None


def fen(x):
    value=number(x)
    if isinstance(x,bool) or value is None or not 0<value<1e6 or abs(value*100-round(value*100))>1e-6:
        raise ValueError('价格精度异常')
    return round(value*100)


def parse(code, day, rows, received, end, source):
    """Reject mismatched identities and provisional revisions; native close labels only."""
    points={}
    opened=cut(day,0)
    for row in rows:
        t=quote_time(row.get('t'))
        if not t or not opened<=t<=end:
            continue
        observed=quote_time(row.get('observed_at',received))
        if not observed or observed>received or t>observed or t.second or t.microsecond:
            continue
        if (str(row.get('interval','1')) not in ('1','1m') or row.get('cq','n')!='n'
                or any(row.get(k) not in (None,code,quote_calibrate.full_symbol(code))
                       for k in ('code','dm','full_code','ts_code'))
                or number(row.get('sf',0))!=0):
            raise ValueError('分钟身份或状态异常')
        if row.get('quality','calibrated')!='calibrated':
            continue
        m=int((t-opened).total_seconds()//60)
        o,c,h,l=(fen(row.get(k)) for k in ('o','c','h','l'))
        lots,amt=number(row.get('v')),number(row.get('a',row.get('amount')))
        if not 0<l<=min(o,c)<=max(o,c)<=h:
            raise ValueError('分钟价格异常')
        if m==0 and (l!=h or not number(row.get('pc'))):
            continue
        if lots is None or amt is None or lots<0 or amt<0 or (lots==0)!=(amt==0):
            continue
        if lots and not verified_lots([dict(v=lots,a=amt,h=h/100,l=l/100)]):
            raise ValueError('成交量单位未核实')
        entry=dict(row=[o,c,h,l,int(lots),int(amt)],received=observed.isoformat(),
                   source=source,pc=fen(row['pc']) if m==0 else None)
        if m in points and points[m]!=entry:
            raise ValueError('同一时点分钟冲突')
        points[m]=entry
    return points


def merge(out, points):
    for m,r in points.items():
        key=str(m)
        if key in out and (out[key]['row']!=r['row'] or out[key]['pc']!=r['pc']):
            raise ValueError('分钟修订或来源冲突')
        out.setdefault(key,r)


async def local(day, codes, end, at):
    # Calibrated rows have no 09:30 auction bar. Reuse the original chart
    # receipt for that bar when available, otherwise fetch one native prefix.
    by_code=await quote_calibrate.read_minutes(codes,day,at)
    async with engine.connect() as conn:
        charts=(await conn.execute(text("""
            SELECT DISTINCT ON(api) api,id,payload,fetched_at FROM wb_evidence_history
            WHERE trade_date=:d AND api=ANY(CAST(:keys AS text[])) AND status='ready'
            AND fetched_at>=:opening AND fetched_at<=:at
            ORDER BY api,fetched_at DESC,id DESC"""),
            dict(d=day,keys=['chart_intraday_1:'+k for k in codes],opening=cut(day,0),at=at))).mappings().all()
    cdata={x['api'].split(':')[1]:x for x in charts}
    result={}
    for k in codes:
        points={}
        try:
            cal=[v for v in by_code.get(k,[]) if v.get('source') in ('kline_vip_history','kline_history')]
            merge(points,parse(k,day,cal,at,end,'wb_market_minute_calibration'))
            if k in cdata:
                r=cdata[k]
                merge(points,parse(k,day,records(r['payload']),quote_time(r['fetched_at']),end,
                                   'chart_intraday_1:'+str(r['id'])))
            result[k]=points
        except (ValueError,TypeError,OverflowError):
            result[k]=None
    return result


async def backstop(code,day,start,i,timeout):
    # No independent network path or rate limit. The gateway shares slots and
    # budgets across collection, charts and this low-priority research reader.
    end=cut(day,i)
    args=quote_calibrate.minute_request(code,'kline_vip_history',
                                       [cut(day,j) for j in range(start,i+1)])
    args['lt']=60
    try:
        response=await asyncio.wait_for(liangmai.chart_request('kline_vip_history',args,
                timeout=timeout,on_attempt=lambda:None),timeout=timeout+1)
    except (TimeoutError, OSError):
        return {},'timeout'
    at=clock()
    if not response.get('ok'):
        status=str(response.get('code'))
        return {},status if status in ('401','403','429','60036','token_missing') else 'unavailable'
    if not end<=at<=end+SPAN:
        return {},'late'
    return parse(code,day,records(response.get('data')),at,end,'kline_vip_history'),'ok'


def opening_limits(code, name, day, opening, observed):
    """Research-only 10% band for an ordinary main-board opening. Never live order evidence."""
    from app.shadow.feed_pool import ordinary
    t=cut(day,0)
    if (not ordinary(code,name) or not observed or observed.tzinfo is None or
            not t<=observed<cut(day,870) or quote_time(opening.get('t'))!=t):
        raise ValueError('缺少当日开盘原件')
    points=parse(code,day,[opening],observed,t,'native')
    row=points.get(0)
    if not row or row['row'][4]<=0 or row['row'][5]<=0 or row['pc']<100:
        raise ValueError('未核实开盘竞价量价')
    pc=row['pc']
    hi,lo=(pc*110+50)//100,(pc*90+50)//100
    if not lo<=row['row'][1]<=hi:
        raise ValueError('开盘价超出普通股限价')
    return dict(t=day,code=code,name=name,base=pc/100,h=hi/100,l=lo/100,
                source='shadow_ordinary_opening',observed_at=row['received'],
                quote_at=t.isoformat(),simulation_only=True,execution_eligible=False)


async def peer_changes(t, batch, codes):
    """Use the very same received market slice as breadth, excluding all repeat ticks."""
    if not codes or not batch.get('ok'):
        return {}
    async with engine.connect() as c:
        rows=await c.execute(text("""
            SELECT DISTINCT ON (code) code, price, prev_close
            FROM wb_market_minute WHERE trade_date=:day AND code=ANY(CAST(:codes AS text[]))
                AND batch_id=:batch AND observed_at=:observed AND quality='ok'
                AND minute BETWEEN :start AND :end AND source_at>:start AND source_at<=:end
                AND source_at<=observed_at AND price>0 AND prev_close>0
            ORDER BY code,source_at DESC
        """),dict(day=t.date(), codes=sorted(codes), batch=batch['batch'],
                  observed=quote_time(batch['observed']), start=t-timedelta(minutes=1), end=t))
    return {row.code:round((float(row.price)/float(row.prev_close)-1)*100,4) for row in rows}
