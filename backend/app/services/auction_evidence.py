"""One auction snapshot from four top-50 rankings, never a full-market claim."""
import asyncio
from app.liangmai.parsing import records, source_date, number

RANKINGS = ('auction_morning_grab_amount','auction_morning_grab_turnover',
            'auction_morning_grab_open','auction_morning_grab_change')
FIELDS = ('qczf','qccje','qcwtje','openAmt')


# Auction match price as the provider actually spells it. In this snapshot the
# four rankings carry NO match price at all (only qczf/qccje/qcwtje/openAmt), so
# these stay unused and the check reports every code as absent — never as passed.
MATCH_PRICE_FIELDS = ('当前价', '最新价', '现价', 'p')


def merge_rankings(results, day):
    """Only same-day opening auctions; conflicting numeric evidence is excluded."""
    indexed, conflicts, coverage = {}, set(), {}
    for api in RANKINGS:
        response = results.get(api,{})
        rows = records(response.get('data')) if response.get('ok') else []
        valid = [r for r in rows if source_date(r.get('time')) == day and str(r.get('period')) == '0']
        coverage[api] = len(valid)
        for row in valid:
            code = str(row.get('code') or '').split('.')[0]
            if len(code)!=6 or not code.isdigit(): continue
            target = indexed.setdefault(code, {**row,'code':code,'_auction_sources':[]})
            target['_auction_sources'].append(api)
            for key in FIELDS:
                left,right=number(target.get(key)),number(row.get(key))
                if left is not None and right is not None and abs(left-right)>max(.0001,abs(left)*1e-6):
                    conflicts.add(code)
                elif left is None and right is not None: target[key]=row[key]
    rows=[r for code,r in sorted(indexed.items()) if code not in conflicts]
    return dict(ok=bool(rows),code=0 if rows else 'auction_unavailable',data=rows,
                msg=f'竞价四榜去重{len(rows)}只；冲突{len(conflicts)}只暂不参与',
                _meta=dict(coverage=coverage,conflictCodes=sorted(conflicts),partial=any(not coverage[a] for a in RANKINGS)))


async def collect(day):
    from app.services import workbench as wb
    responses=await asyncio.gather(*(wb.liangmai.call(api,dict(tradeDate=day,period='0',type=str(i+1)),ttl=30,timeout=8) for i,api in enumerate(RANKINGS)))
    results=dict(zip(RANKINGS,responses))
    for api,response in results.items():
        await wb.save_evidence('auction_rank:'+api,day,response)
    return merge_rankings(results,day)
