"""Freeze a forward-only comparison of hot main-board stocks inside/outside the prior pool."""
import asyncio
import json
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.liangmai.client import liangmai
from app.liangmai.parsing import number,snapshot_records
from app.services.data_evidence import SH
from app.services.paper_account import fresh


def read(route):
    with urlopen('http://127.0.0.1:8899/api/workbench/'+route,timeout=15) as response:
        return json.load(response)


async def main():
    started=datetime.now(SH)
    day=started.date().isoformat()
    target=ROOT/'data'/'research'/'strength_comparison'/f'{day}.json'
    if target.exists():
        print('already frozen',target)
        return
    if not '09:35'<=started.strftime('%H:%M')<'11:30':
        raise SystemExit('Outside morning observation hours')
    screen=read(f'screen?day={day}&phase=live&mode=short')
    desk=read(f'execution-desk?day={day}')
    mood=read(f'market-mood?day={day}')
    pool={row['code'] for row in desk['funnel']['decisions']}
    if not pool or not screen['is_trade_day']:
        raise SystemExit('Prior pool or trading calendar unavailable')
    sectors={row['name']:row['count'] for row in mood['sectors']}
    groups={'pool':[],'outside':[]}
    for row in screen['rows']:
        code=row['code']
        if (not code.startswith(('600','601','603','605','000','001','002','003'))
                or 'ST' in row['name'].upper() or '退' in row['name'] or not sectors.get(row['industry'])
                or not 2<=(number(row['pct_chg']) or 0)<8 or (number(row['amount']) or 0)<1e8
                or row.get('score') is None):
            continue
        groups['pool' if code in pool else 'outside'].append(row)
    # Same ranking and observation budget in each arm, established before subsequent returns.
    selected=[]
    for group,rows in groups.items():
        industries=Counter()
        for row in sorted(rows,key=lambda r:(-r['score'],-r['amount'],r['code'])):
            if industries[row['industry']]>=2: continue
            selected.append((group,row));industries[row['industry']]+=1
            if sum(industries.values())==10:break
    if not selected:raise SystemExit('No eligible observations')
    await liangmai.connect()
    try:
        response=await liangmai.call('market_quote_multi',{'stock_codes':','.join(r['code'] for _,r in selected)},ttl=0)
    finally:await liangmai.close()
    now=datetime.now(SH)
    quotes={q['code']:q for q in snapshot_records(response.get('data'))}
    frozen=[]
    for group,r in selected:
        q=quotes.get(r['code'],{})
        ok=fresh(q,now) and 2<=(number(q.get('pc')) or 0)<8
        frozen.append(dict(group=group,code=r['code'],name=r['name'],industry=r['industry'],sector_limit_ups=sectors[r['industry']],
                           screen_at=r['source_at'],score=r['score'],quote_at=q.get('t'),observed_price=q.get('p') if ok else None,
                           pct=q.get('pc'),status='observed' if ok else 'quote_missing_or_outside_range'))
    doc=dict(day=day,frozen_at=now.isoformat(),started_at=started.isoformat(),source_date=desk['funnel']['source_date'],
             rule='主板非ST，行业涨停≥1，截面涨幅[2,8)%、成交额≥1亿；池内外各按评分、成交额降序取至多10只，每行业最多2只；以两分钟内同日报价再核对。',rows=frozen)
    target.parent.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(mode='w',encoding='utf8',dir=target.parent,delete=False) as tmp:
        json.dump(doc,tmp,ensure_ascii=False,indent=2)
    try:os.link(tmp.name,target)
    finally:Path(tmp.name).unlink()
    print(doc['frozen_at'],[(r['group'],r['name'],r['observed_price']) for r in frozen])
if __name__=='__main__':asyncio.run(main())
