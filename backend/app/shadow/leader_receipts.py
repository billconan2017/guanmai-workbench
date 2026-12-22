"""Prior-session evidence for the research account. No reads of today's closing data."""
from collections import defaultdict

from sqlalchemy import text

from app.liangmai.parsing import number
from app.services.data_evidence import quote_time
from app.shadow import leadership
from app.shadow.feed_rules import cut

LOOKBACK = 5


def candle(day, code, receipt):
    """Verify the complete day using only a receipt from that same session."""
    at = quote_time(receipt.get('fetched_at'))
    if not at or at.date().isoformat() != day or at.hour < 15:
        return None
    rows = receipt.get('payload')
    api = receipt.get('api', '')
    if not isinstance(rows, list) or not rows or not isinstance(rows[-1], dict):
        return None
    if api == 'intraday_5:'+code:
        expected = [cut(day,i) for i in (*range(5,121,5), *range(215,331,5))]
        if len(rows)!=48 or any(not isinstance(r,dict) or quote_time(r.get('t')) != t for r,t in zip(rows,expected)):
            return None
    elif api.startswith('paper_daily:') and api.endswith(':'+code) and rows[-1].get('t')==day:
        rows = rows[-1:]
    else:
        return None
    for row in rows:
        o,c,h,l = (number(row.get(k)) or 0 for k in ('o','c','h','l'))
        if (not 0 < l <= min(o,c) <= max(o,c) <= h or number(row.get('sf',0))!=0
                or any(str(row[k]).split('.')[0]!=code for k in ('code','dm','full_code') if row.get(k))
                or row.get('cq','n')!='n'):
            return None
    if sum(number(r.get('v')) or 0 for r in rows) <= 0:
        return None
    return dict(day=day, opening=number(rows[0]['o']), price=number(rows[-1]['c']),
                previous=number(rows[0].get('pc')), receipt=receipt['id'], received=at.isoformat())


def first_bearish(code, identity, since, receipts):
    """A delayed first negative candle is valid. A second negative candle is not."""
    if not identity or identity.get('eligible') is not True or not 1<=len(since)<=LOOKBACK:
        return None
    pc, path = identity['price'], []
    for day in since:
        verified = [r for r in (candle(day,code,x) for x in receipts.get((day,code),())) if r]
        if not verified:
            return None
        bar = verified[0]
        if (bar['previous']!=pc or any(any(r[k]!=bar[k] for k in ('opening','price','previous'))
                                      for r in verified[1:])):
            return None
        # No inferred continuity across a missing day, suspension or adjustment.
        if (bar['price'] < bar['opening']) != (day==since[-1]):
            return None
        pc=bar['price']
        path.append(bar)
    return dict(code=code,name=identity['name'],price=pc,pre_streak=identity['height'],
                board_day=identity['anchor_day'],signal_day=since[-1],opening=bar['opening'],
                bars=path,identity=identity,received=bar['received'])


async def pools(conn, sessions):
    if not sessions:
        return {}
    entries=await conn.execute(text("""
        SELECT DISTINCT ON(trade_date) trade_date,id,payload,fetched_at FROM wb_evidence_history
        WHERE trade_date=ANY(CAST(:dates AS text[])) AND api='stockpool_limit_up' AND status='ready'
          AND fetched_at>=:start AND fetched_at<:stop
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date=trade_date::date
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::time >= time '15:00'
        ORDER BY trade_date,fetched_at DESC,id DESC
    """),dict(dates=sessions,start=cut(sessions[0],330),stop=cut(sessions[-1],870)))
    return {r['trade_date']:r for r in entries.mappings() if isinstance(r['payload'],list) and r['payload']}


def anchors(sessions, books):
    """Most recent seal wins. No reusing a superseded leadership observation."""
    found, pending, seen = {}, {}, set()
    for i in range(len(sessions)-1, max(3,len(sessions)-LOOKBACK-2), -1):
        d=sessions[i]
        if d not in books:
            break
        if i<len(sessions)-1:
            frame=sessions[i-4:i+1]
            if not all(t in books for t in frame):
                break
            hist=[(t,books[t]['payload']) for t in frame]
            for fn,target in ((leadership.identify,found),(leadership.watch_starts,pending)):
                for k,v in fn(hist).items():
                    if k not in seen:
                        target[k]=dict(v, pool_receipts=[books[t]['id'] for t in frame])
        seen.update(r.get('dm') for r in books[d]['payload'] if isinstance(r,dict))
    return found,pending


async def price_history(conn, sessions, codes):
    data=defaultdict(list)
    if not codes:
        return data
    hits = await conn.execute(text("""
        SELECT DISTINCT ON(trade_date,api) trade_date,api,id,fetched_at,
               CASE WHEN api LIKE 'paper_daily:%' THEN jsonb_build_array(payload->-1) ELSE payload END AS payload
        FROM wb_evidence_history
        WHERE trade_date=ANY(CAST(:dates AS text[])) AND status='ready'
          AND (api=ANY(CAST(:bars AS text[])) OR (api LIKE 'paper_daily:%' AND right(api,6)=ANY(CAST(:codes AS text[]))))
          AND fetched_at>=:start AND fetched_at<:stop
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date=trade_date::date
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::time >= time '15:00'
        ORDER BY trade_date,api,fetched_at DESC,id DESC
    """),dict(dates=sessions, codes=list(codes), bars=['intraday_5:'+k for k in codes],
              start=cut(sessions[0],330),stop=cut(sessions[-1],870)))
    for row in hits.mappings():
        data[row['trade_date'],row['api'][-6:]].append(row)
    return data


async def resolve(conn, previous_sessions):
    """Return passing names and separate, auditable identity/shape diagnostics."""
    days=previous_sessions[-(LOOKBACK+5):]
    books=await pools(conn,days)
    found,pending=anchors(days,books)
    history=await price_history(conn, days[-LOOKBACK:],found)
    passed, rejected={},{}
    for k,identity in found.items():
        since=days[days.index(identity['anchor_day'])+1:]
        proof=first_bearish(k,identity,since,history)
        if proof:
            passed[k]=proof
        else:
            rejected[k]='日K缺证' if any(not history.get((t,k)) for t in since) else '首阴或连续量价未通过'
    return passed,dict(asof=days[-1],missing_days=[t for t in days if t not in books],
                       identities=found,pending=pending,rejected=rejected,
                       passed=sorted(passed),short_history=len(days)<6)



def _why_not(row, universe):
    sector=row.get('hy')
    group=[r for r in universe if r.get('hy')==sector and r.get('dm')!=row.get('dm')]
    if not sector:
        return '行业未核实'
    if not group:
        return '当日同行无其他涨停，缺少跟随'
    if row.get('fbt') and any(str(r.get('fbt','999999'))<=str(row['fbt']) for r in group):
        return '未在行业内独立率先封板'
    return '持续领先或同业封板扩散未通过'


async def study(conn, sessions):
    day=sessions[-1]
    passed, audit=await resolve(conn,sessions)
    recent=await pools(conn,sessions[-2:])
    result=dict(day=day,status='missing',reason='',items=[],missing_days=audit['missing_days'],excluded_high=[])
    if day not in recent or len(sessions)<6:
        result['reason']='等待当日收盘涨停池' if day not in recent else '交易日序列不足'
        return result
    for k,entry in {**audit['identities'],**audit['pending']}.items():
        if k in passed:
            item=passed[k]
            stage='首阴通过'
            detail=f"第{len(item['bars'])}个交易日首次收阴 · 开 {item['opening']:.2f} 收 {item['price']:.2f}"
        elif k in audit['pending']:
            stage,detail='待扩散','新题材持续性未确认，仅观察'
        elif audit['rejected'].get(k)=='日K缺证':
            stage,detail='行情待核','连续日线收件不足，不推断首阴'
        else:
            stage,detail='未通过','未确认首次收阴或连续量价有冲突'
        result['items'].append(dict(entry,code=k,stage=stage,detail=detail))
    # Today's newly qualified leaders are potential future observations, never today's first yin.
    today_books=await pools(conn,sessions[-5:])
    if len(today_books)==5:
        hist=[(d,today_books[d]['payload']) for d in sessions[-5:]]
        for k,v in leadership.identify(hist).items():
            result['items'].append(dict(v,code=k,stage='持续观察',detail='当日涨停，尚未出现首阴'))
    rank={'首阴通过':0,'持续观察':1,'待扩散':2,'行情待核':3,'未通过':4}
    result['items'].sort(key=lambda v:(rank[v['stage']],-v['followers'],v['code']))
    prior=sessions[-2]
    if prior in recent and all(d not in audit['missing_days'] for d in sessions[-6:]):
        pool=recent[prior]['payload']
        known=leadership.identify([(t,r['payload']) for t,r in
            sorted((await pools(conn,sessions[-6:-1])).items())])
        for r in pool:
            if isinstance(r,dict) and (number(r.get('lbc')) or 0)>=3 and r.get('dm') not in known:
                result['excluded_high'].append(dict(code=r.get('dm'),name=r.get('mc'),day=prior,
                    height=r['lbc'],reason=_why_not(r,pool)))
    partial=bool(audit['missing_days'] or any(x['stage']=='行情待核' for x in result['items']))
    result.update(status='partial' if partial else 'ready',reason='有历史收件待核' if partial else '')
    return result
