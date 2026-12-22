"""Cross-check a dated research cohort against the next session's unadjusted close."""
import argparse
import asyncio
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from statistics import mean

from dotenv import dotenv_values
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))


async def review(day):
    from app.database import engine
    from app.liangmai.client import liangmai
    from app.liangmai.parsing import records, snapshot_records, number
    from app.services.data_evidence import SH
    from app.services.market_session import stored_calendar
    from app.services.session_marks import verify

    sessions = sorted(set(await stored_calendar()))
    if day not in sessions or sessions[-1] <= day:
        raise ValueError('Missing exchange session')
    end = sessions[sessions.index(day) + 1]
    target = datetime.combine(date.fromisoformat(end), time(15), SH)
    if datetime.now(SH) < target:
        raise ValueError('Session still open')
    await liangmai.connect()
    try:
        async with engine.connect() as conn:
            samples = (await conn.execute(text("""SELECT study, cohort, code, observed_at, evidence
                FROM wb_selection_observations WHERE trade_date=:day ORDER BY study,cohort,code"""),
                {'day': day})).mappings().all()
            if not samples:
                raise ValueError('No observations')
            async def payload(api, session=end):
                return (await conn.execute(text("""SELECT payload FROM wb_evidence WHERE
                    trade_date=:day AND api=:api AND status IN ('ready','local')"""),
                    {'day': session, 'api': api})).scalar() or []
            def quotes(rows):
                return {q['code']: q for q in snapshot_records(rows)}
            previous = quotes(await payload('market_snapshot_all',day))
            closing = quotes(await payload('market_snapshot_all'))
            limits = {r['dm']: label for api,label in [('stockpool_limit_up','涨停'),('stockpool_limit_down','跌停')]
                      for r in records(await payload(api)) if r.get('dm')}
            cache = {}
            rows = []
            for item in samples:
                code = item['code']
                quote = closing.get(code,{})
                if code not in cache:
                    result = verify(target, datetime.now(SH), quote, records(await payload('intraday_5:'+code)))
                    saved = (await conn.execute(text("""SELECT price,quote_at,bar_at FROM wb_selection_closes
                        WHERE trade_date=:end AND code=:code"""), dict(end=target.date(),code=code))).mappings().first()
                    if 'price' not in result and saved and number(quote.get('p'))==float(saved['price']):
                        result = dict(price=float(saved['price']),quote_at=saved['quote_at'].isoformat(),
                                      bar_at=saved['bar_at'].isoformat())
                    if 'price' not in result and quote:
                        compact = end.replace('-','')
                        raw = await liangmai.call('kline_history', dict(full_code=code,interval='5',cq='n',
                            st=compact+'145000',et=compact+'150000',lt=5), ttl=0)
                        result = verify(target, datetime.now(SH), quote, records(raw.get('data')))
                    cache[code] = result
                mark = cache[code]
                ev = item['evidence']
                ref = number(ev.get('observed_price', ev.get('price')))
                prior = previous.get(code,{})
                flags = []
                if code in limits:
                    flags.append('次日收盘'+limits[code])
                if quote and quote.get('h') == quote.get('l'):
                    flags.append('次日单一价格')
                basis = (str(prior.get('t',''))[:10] == day and str(prior.get('t',''))[11:16] >= '15:00'
                         and number(prior.get('p')) is not None and number(quote.get('yc')) is not None
                         and abs(float(prior['p'])-float(quote['yc'])) < .005)
                pct = None
                if not basis:
                    flags.append('跨日价格基准待核验')
                elif ref and ref > 0 and 'price' in mark:
                    pct = 100*(mark['price']/ref-1)
                rows.append(dict(study=item['study'],cohort=item['cohort'],code=code,name=ev['name'],
                                 sector_limit_ups=ev.get('sector_count',ev.get('sector_limit_ups')),
                                 observation=ev.get('quote_at',ev.get('source_at')),observed_price=ref,
                                 close=mark.get('price'),verification=mark,change_pct=pct,flags=flags))
        verified = [dict(day=target.date(),code=code,price=mark['price'],
                         quote_at=datetime.fromisoformat(mark['quote_at']),bar_at=datetime.fromisoformat(mark['bar_at']))
                    for code,mark in cache.items() if 'price' in mark]
        if verified:
            async with engine.begin() as conn:
                await conn.execute(text("""INSERT INTO wb_selection_closes(trade_date,code,price,quote_at,bar_at)
                    VALUES(:day,:code,:price,:quote_at,:bar_at)
                    ON CONFLICT(trade_date,code) DO UPDATE SET price=excluded.price,
                    quote_at=excluded.quote_at,bar_at=excluded.bar_at"""),verified)
        groups = defaultdict(list)
        for row in rows:
            groups[row['study']+'/'+row['cohort']].append(row)
        summary = {}
        for key,group in groups.items():
            values = [r['change_pct'] for r in group if r['change_pct'] is not None]
            summary[key] = dict(total=len(group),compared=len(values),up=sum(v>0 for v in values),
                                mean_pct=round(mean(values),3) if values else None)
        target_file = ROOT/'data/research/strength_comparison'/f'{day}_review_{end}.json'
        target_file.parent.mkdir(parents=True,exist_ok=True)
        from tempfile import NamedTemporaryFile
        with NamedTemporaryFile(mode='w',encoding='utf-8',dir=target_file.parent,delete=False) as output:
            json.dump(dict(observation_day=day,close_day=end,summary=summary,rows=rows),output,ensure_ascii=False,indent=2)
        os.replace(output.name,target_file)
        print(day,end,summary,flush=True)
    finally:
        await liangmai.close()
        await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('day',type=date.fromisoformat)
    args = parser.parse_args()
    os.environ.update({k:v for k,v in dotenv_values(Path.home()/'.config/guanmai/runtime.env').items() if v is not None})
    os.environ.update(PG_HOST=str(Path(os.environ['GUANMAI_STATE'])/'socket'),PG_PASSWORD='')
    logging.disable(logging.CRITICAL)
    asyncio.run(review(args.day.isoformat()))
