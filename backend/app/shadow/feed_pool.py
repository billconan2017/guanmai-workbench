"""Pin the original close and opening receipts, never a later rebuilt screen."""
import asyncio
import re

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number
from app.services import disclosure_guard
from app.services.data_evidence import quote_time
from app.services.recent_replay import choose_candidates
from app.services.selection_funnel import STRATEGY, LIMITS
from app.shadow import leader_receipts
from app.shadow.feed_rules import cut

MAIN = re.compile(r'(?:60[0135]|00[0123])\d{3}')


def ordinary(code, name):
    name = str(name or '').strip().upper()
    return bool(MAIN.fullmatch(code) and name and not name.isnumeric()
                and not name.startswith(('N','C','S')) and 'ST' not in name and '退' not in name)


def _frozen_exclusions(payload, day, stamp):
    """Reproduce the original auction universe, not today's current warning list."""
    if 'disclosure' not in payload:  # Old receipts predate the disclosure gate.
        return {}
    snapshot = payload['disclosure']
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('blocked'), list):
        raise ValueError('竞价公告凭据格式异常')
    checked = quote_time(snapshot.get('asof'))
    if not checked or checked.date().isoformat() != day or checked > stamp:
        raise ValueError('竞价公告核验时刻异常')
    blocked = {}
    for row in snapshot['blocked']:
        if (not isinstance(row, dict) or not isinstance(row.get('code'), str)
                or not re.fullmatch(r'[0-9]{6}', row['code'])
                or not isinstance(row.get('reason'), str) or not row['reason']):
            raise ValueError('竞价风险标的缺少凭据')
        for field in ('received_at', 'available_at'):
            if row.get(field) is not None:
                at = quote_time(row[field])
                if not at or at > checked:
                    raise ValueError('竞价风险证据晚于筛选')
        blocked[row['code']] = row
    return blocked


def verify(day, previous, frozen, batch, selected, auction, leaders):
    close_time, stamp, observed = [quote_time(r['created_at']) for r in (frozen,batch,auction)]
    p = batch['payload']
    if (not cut(previous,330)<=close_time<cut(previous,870)
            or not cut(day,-4)<=observed<=stamp<cut(day,0)
            or p['previous_date']!=previous or p['primary']!=STRATEGY):
        raise ValueError('冻结日期或时段不符')
    review = {r['code']:r for r in frozen['payload']['rows']}
    if len(review)!=len(frozen['payload']['rows']):
        raise ValueError('前晚池重复')
    official = [s for s in p['signals'] if s['strategy']==STRATEGY]
    raw = auction['payload']
    excluded = _frozen_exclusions(p, day, stamp)
    picked = choose_candidates(raw,day,set(review)-excluded.keys(),limit=LIMITS['auction'])
    ordered = [r['code'] for r in picked]
    chosen = {x['code'] for x in p['auction_decisions'] if x.get('selected')}
    if (ordered != [x['row']['code'] for x in official] or chosen!=set(ordered)
            or set(selected)!=chosen or len(selected)!=len(official)):
        raise ValueError('正式候选与竞价批次不一致')
    proof = {}
    for r,s in zip(picked,official):
        k=r['code']
        archived=selected[k]
        if (quote_time(s.get('auction_fetched_at'))!=observed or quote_time(archived['created_at'])!=stamp
                or s.get('previous_date')!=previous or s.get('origin')!='prospective'
                or any(s['row'].get(key)!=r.get(key) or archived['row'].get(key)!=r.get(key)
                       for key in ('name','score','signal_date','auction_pct','auction_amount','auction_order'))):
            raise ValueError('正式原件未核平')
        proof[k]=archived['id']
    extra = choose_candidates(raw, day, set(leaders)-chosen-excluded.keys(), limit=LIMITS['auction'])
    roster = {}
    skipped = {code:'公告风险：'+row['reason'] for code,row in excluded.items()
               if code in review or code in leaders}
    for rank,r in enumerate(picked+extra,1):
        k=r['code']
        identity = review[k] if k in chosen else leaders[k]
        pc=number(identity.get('price'))
        if (not ordinary(k,r['name']) or identity['name']!=r['name'] or not pc or pc<1
                or sum(str(a.get('code') or a.get('dm') or '').split('.')[0]==k for a in raw)!=1):
            skipped[k]='证券身份、昨收或竞价唯一性未核实'
            continue
        board=leaders.get(k)
        if board and (board['price']!=pc or board['name']!=r['name']):
            board=None
        roster[k]=dict(code=k,name=r['name'],rank=rank,score=r['score'],formal=k in chosen,board=board,
                       base=pc, auction_at=observed.isoformat(), auction_amount=r['auction_amount'],
                       auction_pct=r['auction_pct'], auction_order=r['auction_order'],
                       auction_id=auction['id'],signal_id=proof.get(k))
    return dict(roster=roster,skipped=skipped,review_count=len(review),official_count=len(ordered),
                previous=previous,review_at=close_time.isoformat(),batch_at=stamp.isoformat(),
                leaders_candidates=sorted(set(leaders)-excluded.keys()),
                leaders_qualified=[k for k,r in roster.items() if r['board']])


async def read(day, days, now):
    prior=days[-2]
    async with engine.connect() as conn:
        batch=(await conn.execute(text("""SELECT created_at,payload FROM wb_paper_batches
            WHERE trade_date=:day AND phase='pre' AND created_at<=:at"""),dict(day=day,at=now))).mappings().first()
        if not batch:
            return None
        frozen=(await conn.execute(text("""SELECT created_at,payload FROM wb_paper_batches
            WHERE trade_date=:d AND phase='review'"""),dict(d=prior))).mappings().first()
        auction=(await conn.execute(text("""SELECT id,payload,fetched_at AS created_at
            FROM wb_evidence_history WHERE trade_date=:day AND api='auction_morning_grab_amount'
            AND fetched_at>=:start AND fetched_at<=:until AND status='ready'
            ORDER BY fetched_at DESC,id DESC LIMIT 1"""),
            dict(day=day,start=cut(day,-4),until=batch['created_at']))).mappings().first()
        if not frozen or not auction:
            return None
        hits=(await conn.execute(text("""SELECT id,code,created_at,evidence->'row' AS row
            FROM wb_paper_signals WHERE trade_date=:day AND strategy=:strategy AND created_at<=:at"""),
            dict(day=day,strategy=STRATEGY,at=now))).mappings().all()
        selected={r['code']:r for r in hits}
        if len(selected)!=len(hits):
            raise ValueError('重复信号')
        leaders, audit = await leader_receipts.resolve(conn,days[:-1])
    # Check again for disclosures received between the official pre batch and
    # this independent observation. Never change which official rows we verify.
    risk = await asyncio.to_thread(disclosure_guard.screening, day, now)
    accepted = {k:v for k,v in leaders.items() if ordinary(k,v['name'])
                and not disclosure_guard.block_for(risk,k,v['name'])}
    result=verify(day,prior,frozen,batch,selected,auction,accepted)
    for code,row in list(result['roster'].items()):
        block = disclosure_guard.block_for(risk,code,row['name'])
        if block:
            del result['roster'][code]
            result['skipped'][code] = '公告风险：'+block['reason']
    result['leadership']=audit
    return result
