"""Cash turnover and breadth of classified A-shares in one observed local source minute."""
import asyncio
import json
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from statistics import median

from sqlalchemy import text

from app.chart_feed.cache import ttl_singleflight
from app.database import engine
from app.liangmai.parsing import records
from app.services.data_evidence import quote_time, SH
from app.services.market_minute_coverage import latest_coverage

INDEX = Path(__file__).resolve().parents[3] / 'frontend/dist/assets/local-industry-index.json'


@lru_cache(maxsize=1)
def _index(path, version):
    return json.loads(path.read_text())


def classification(day):
    from app.services import classify
    doc=classify.load_day(day)
    if doc and doc.get('stocks'):
        return {c:b['board'] for c,b in doc['stocks'].items()
                if b.get('board_src') not in ('unclassified','local_fit')},day
    try:
        data = _index(INDEX, INDEX.stat().st_mtime_ns)
        if data.get('available') and data.get('through') and data['through']<=day:
            return data.get('codes',{}),data['through']
    except (OSError, ValueError):
        pass
    return {}, None


def aggregate(rows, industries):
    grouped = defaultdict(list)
    for code,pct,amount in rows:
        name = industries.get(code)
        if name and pct is not None:
            grouped[name].append((float(pct),amount))
    result = []
    for name, values in grouped.items():
        changes = [x[0] for x in values]
        amounts = [x[1] for x in values if x[1] is not None]
        up = sum(x>0 for x in changes)
        result.append(dict(name=name, median_change_pct=round(median(changes),3), up=up,
                           count=len(values), up_pct=round(100*up/len(values),2),
                           turnover=float(sum(amounts)) if amounts else None, amount_count=len(amounts)))
    return sorted(result,key=lambda r:(-r['median_change_pct'],r['name']))


def industry_net_flow(day, industries, codes, body, now):
    source='flow_main_inflow_rate_rank'
    ranking=body.get('stock_ranking') or {}
    stocks=body.get('stocks') or []
    # Older complete partitions predate batch_complete. A bounded preview never
    # represents a full provider packet, even when every retained row is valid.
    verified_packet = ranking.get('complete') is True or (
        ranking.get('batch_complete') is True and ranking.get('capture') == 'gateway'
    )
    if (body.get('day')!=day or ranking.get('source_api')!=source or not verified_packet
            or not stocks or ranking.get('row_count')!=len(stocks)):
        return None
    eligible=set(codes)
    universe=Counter(industries[code] for code in eligible if industries.get(code))
    totals=defaultdict(Decimal)
    counts=Counter()
    times=[]
    seen=set()
    conflicts=set(ranking.get('conflict_codes') or [])
    for row in stocks:
        code=row.get('code')
        if code in seen or code in conflicts:
            return None
        seen.add(code)
        if code not in eligible or not industries.get(code) or row.get('source_api')!=source:
            continue
        at=quote_time(row.get('source_at'))
        if at is None or at>now or at.astimezone(SH).date().isoformat()!=day:
            continue
        try:
            amount=Decimal(str(row.get('net_inflow')))
        except InvalidOperation:
            continue
        if amount.is_finite():
            name=industries[code]
            totals[name]+=amount
            counts[name]+=1
            times.append(at)
    if not times:
        return None
    groups=[dict(name=name,net_inflow=float(amount),priced=counts[name],members=universe[name])
            for name,amount in totals.items()]
    groups.sort(key=lambda r:(-r['net_inflow'],r['name']))
    return dict(items=groups,source_api=source,unit='CNY',stocks=sum(counts.values()),
                universe=len(eligible),source_rows=len(stocks),raw_rows=ranking.get('raw_rows',len(stocks)),
                duplicate_rows=ranking.get('duplicate_rows',0),conflict_count=len(conflicts),
                first_at=min(times).isoformat(),last_at=max(times).isoformat())


def local_net_flow(day,industries,codes,now):
    from app.chart_feed.market_snapshots import archive_store
    snapshot=archive_store.read('capital-flow',day,intraday_only=True)
    return industry_net_flow(day,industries,codes,snapshot.body,now) if snapshot else None


async def youzi_industry_net(day, industries):
    """柚子全市场逐股主力净额按申万一级归集（元→亿）。

    只读当日 youzi_fund_daily 归档；源接口只有当日快照，历史日期无归档则返回 None。
    净额口径与量脉 flow 行业资金不同源，仅作并排参考，不与量脉行业表混算。
    """
    async with engine.connect() as db:
        payload = (await db.execute(text("""SELECT payload FROM wb_evidence
            WHERE trade_date=:day AND api='youzi_fund_daily' AND status IN ('ready','local')"""),
            dict(day=day))).scalar()
    if not isinstance(payload, dict):
        return None
    rows = payload.get('rows') or []
    totals, counts = {}, {}
    for r in rows:
        name = industries.get(str(r.get('code') or '').strip())
        main = r.get('main')
        if not name or main is None:
            continue
        try:
            main = float(main)
        except (TypeError, ValueError):
            continue
        totals[name] = totals.get(name, 0.0) + main
        counts[name] = counts.get(name, 0) + 1
    if not totals:
        return None
    return dict(items=[dict(name=n, net_inflow=round(totals[n] / 1e8, 2), priced=counts[n])
                       for n in totals],
                unit='亿', source='youzi_fund_daily',
                source_date=payload.get('source_date') or day)


@ttl_singleflight(seconds=15,maxsize=4)
async def report(day):
    from app.services.workbench import code_of
    now = datetime.now(SH)
    industries, classification_day = await asyncio.to_thread(classification,day)
    async with engine.connect() as db:
        payload = (await db.execute(text("""SELECT payload FROM wb_evidence WHERE trade_date=:day
            AND api='basic_stock_list' AND status IN ('ready','local')"""),dict(day=day))).scalar()
        codes = sorted({s for r in records(payload) if (s:=code_of(r))})
    # Only codes in this day's master count. Each stock contributes its day-to-date
    # cash turnover once, never the sum of cumulative snapshots across minutes.
    cov = await latest_coverage(day,universe=codes,is_trade_day=None,now=now)
    stamp = quote_time(cov.get('minute'))
    async with engine.connect() as db:
        rows = (await db.execute(text("""SELECT code,pct,amount FROM v_minute_ok
            WHERE trade_date=:day AND minute=:stamp AND code=ANY(CAST(:codes AS varchar[]))
            AND observed_at<=:now AND source_at<=:now AND quality='ok'"""),
            dict(day=date.fromisoformat(day),stamp=stamp,codes=codes,now=now))).all() if stamp and industries else []
    items = aggregate(rows,industries)
    net=await asyncio.to_thread(local_net_flow,day,industries,codes,now)
    youzi_net = await youzi_industry_net(day, industries)
    classified = sum(r['count'] for r in items)
    gaps = []
    if not industries:
        gaps.append('本地缺少该日期可用的行业分类')
    if not stamp:
        gaps.append('当日全市场本地分钟截面缺失')
    if cov['valid_n'] is not None and classified < cov['valid_n']:
        gaps.append(f"行业分类覆盖 {classified} / {cov['valid_n']} 只有效报价")
    if any(r['amount_count']<r['count'] for r in items):
        gaps.append('部分行业的累计成交额未覆盖全部样本')
    return dict(day=day,source='wb_market_minute',updated_at=cov.get('source_at'),
                as_of=cov.get('source_at'),src_chain=['wb_market_minute','industry_reference'],
                classification_day=classification_day,classified=classified,valid=cov.get('valid_n'),
                freshness=cov['status'],items=items,gaps=gaps,unit='CNY',industry_net=net,
                youzi_industry_net=youzi_net,
                status='missing' if not items else 'partial' if gaps else 'ready')
