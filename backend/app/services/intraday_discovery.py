"""Prospective additions to the paper watchlist; registration is not a fill."""
from app.services import disclosure_guard
from collections import Counter
import json
from sqlalchemy import text
from app.liangmai.parsing import number,records,snapshot_records
from app.services.data_evidence import quote_time

MODEL='intraday-strength-v1'
LIMIT=6


def timely(item, now, seconds, *, retained_market=False):
    stamp=quote_time(item.get('fetched_at'))
    available = item.get('status') == 'ready' or (retained_market and item.get('status') == 'local')
    return available and stamp and stamp.date()==now.date() and 0<=(now-stamp).total_seconds()<=seconds


def select(ev, now, existing, *, disclosure=None):
    if not '09:35'<=now.strftime('%H:%M')<'11:25':return []
    occupied={r['code'] for r in existing}
    prior=[r for r in existing if r['evidence'].get('origin')==MODEL]
    hm=now.strftime('%H:%M')
    capacity=2 if hm<'10:00' else 4 if hm<'10:30' else LIMIT
    remaining=capacity-len(prior)
    if remaining<=0:return []
    if not all(timely(ev.get(key,{}),now,age,retained_market=key=='market_snapshot_all') for key,age in (
            ('market_snapshot_all',120),('stockpool_strong',600),('stockpool_limit_up',600),('basic_stock_list',86400))):
        return []
    names={str(r.get('dm','')).split('.')[0]:r.get('mc') for r in records(ev['basic_stock_list']['payload'])}
    leaders={r.get('dm'):r for r in records(ev['stockpool_limit_up']['payload'])}
    heat=Counter(r.get('hy') or r.get('hybk') for r in leaders.values())
    quotes={r['code']:r for r in snapshot_records(ev['market_snapshot_all']['payload'])}
    candidates=[]
    for r in records(ev['stockpool_strong']['payload']):
        code=str(r.get('dm',''));name=names.get(code);industry=r.get('hy') or r.get('hybk')
        if not (len(code)==6 and code.isdigit() and code.startswith(('600','601','603','605','000','001','002','003'))):continue
        if code in occupied or code in leaders or not name or name!=r.get('mc') or any(tag in name.upper() for tag in ('ST','退')):continue
        if disclosure and disclosure_guard.block_for(disclosure,code,name):continue
        if not industry or industry=='未归类' or not heat[industry]:continue
        q=quotes.get(code,{})
        t=quote_time(q.get('t'));pct=number(q.get('pc'));amount=number(q.get('cje'));price=number(q.get('p'))
        upper=number(r.get('ztp'))
        if not t or t.date()!=now.date() or not 0<=(now-t).total_seconds()<=120:continue
        if pct is None or not 2<=pct<8 or not amount or amount<1e8 or not price or not upper or not 0<price<upper or (number(q.get('v')) or 0)<=0:continue
        candidates.append(dict(code=code,name=name,industry=industry,sector_count=heat[industry],
                               price=price,pct_chg=pct,amount=amount,source_at=t.isoformat(),upper=upper))
    counts=Counter(r['evidence']['row']['industry'] for r in prior)
    out=[]
    for row in sorted(candidates,key=lambda x:(-x['sector_count'],-x['amount'],x['code'])):
        if counts[row['industry']]>=2 or row['code'] in occupied:continue
        out.append(row);occupied.add(row['code']);counts[row['industry']]+=1
        if len(out)>=remaining:break
    return out


async def register(conn,ev,now,strategy):
    if not '09:35'<=now.strftime('%H:%M')<'11:25':return
    day=now.date().isoformat()
    existing=(await conn.execute(text('SELECT code,evidence FROM wb_paper_signals WHERE trade_date=:d AND strategy=:s'),dict(d=day,s=strategy))).mappings().all()
    n=sum(r['evidence'].get('origin')==MODEL for r in existing)
    warnings=disclosure_guard.screening(day,now)
    for i,row in enumerate(select(ev,now,existing,disclosure=warnings)):
        evidence=dict(row=row,origin=MODEL,version=MODEL,observed_at=now.isoformat(),rank=30+n+i,opening_eligible=False,
                      source_times={k:quote_time(ev[k]['fetched_at']).isoformat() for k in ('stockpool_strong','stockpool_limit_up','market_snapshot_all')})
        await conn.execute(text('INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence,created_at) VALUES(:d,:s,:code,:name,CAST(:e AS JSONB),:at) ON CONFLICT DO NOTHING'),
                           dict(d=day,s=strategy,code=row['code'],name=row['name'],e=json.dumps(evidence,ensure_ascii=False),at=now))
