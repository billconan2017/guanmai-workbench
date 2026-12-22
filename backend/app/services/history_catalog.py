"""Chart-only history reuse. Never changes frozen strategy evidence."""
import asyncio
from datetime import date, datetime, timedelta
from app.services.data_evidence import SH
from pathlib import Path
from sqlalchemy import text
from app.database import engine
from app.config import get_settings
from app.liangmai.parsing import records, source_date, number
from app.services.legacy_history import read_daily


def valid_bars(payload, day):
    result = {}
    for r in records(payload):
        d = source_date(r.get('t'))
        if not d or d >= day:
            continue
        values = {k:number(r.get(k)) for k in ('o','h','l','c')}
        if any(v is None or v <= 0 for v in values.values()):
            continue
        if values['l'] > min(values['o'],values['c']) or values['h'] < max(values['o'],values['c']):
            continue
        result[d] = {**r, **values, 't':d}
    return [result[d] for d in sorted(result)]


def legacy_series(code, day):
    settings = get_settings()
    paths = list(dict.fromkeys(p for p in [settings.legacy_market_db, *settings.legacy_history_archives.split('|')] if p))
    from app.services.history_index import candidate_paths
    paths = candidate_paths(code,paths)
    end = (date.fromisoformat(day)-timedelta(days=1)).isoformat()
    full = code + ('.SH' if code.startswith('6') else '.BJ' if code.startswith(('4','8','9')) else '.SZ')
    series = []
    # Keep each warehouse separate: adjustment conventions may differ.
    for i, path in enumerate(paths):
        data = read_daily(path, full, end, limit=10000)
        if not data.get('items'):
            data = read_daily(path, code, end, limit=10000)
        bars = [{'t':r['trade_date'],'o':r['open'],'h':r['high'],'l':r['low'],'c':r['close'], 'v':r.get('volume'), 'a':r.get('amount')} for r in data.get('items',[])]
        series.append({'key':f'legacy-{i}', 'label':Path(path).stem, 'items':bars,
                       'adjustment':'旧库复权口径未核验，仅供历史查看', 'status':'local' if bars else 'missing',
                       'start':bars[0]['t'] if bars else None,'end':bars[-1]['t'] if bars else None,
                       'count':len(bars),'note':data.get('msg')})
    return series


def select_series(vendor_bars, archives):
    """Choose one coherent series; never concatenate unknown adjustment vintages."""
    candidates = [a for a in archives if a.get('items')]
    if vendor_bars:
        candidates.append({'key':'vendor', 'items':vendor_bars, 'adjustment':'前复权',
                           'status':'ready', 'end':vendor_bars[-1]['t'], 'count':len(vendor_bars)})
    if not candidates:
        return {'items':[], 'status':'missing', 'adjustment':'待采集'}
    # Freshness first; on the same ending day prefer a verified price convention,
    # then the longest local series. No synthetic bars or cross-vintage joins.
    return max(candidates, key=lambda a:(a.get('end') or '', a.get('key') in ('vendor','unified'), len(a['items'])))


def chart_cutoff(day, view='signal', today=None):
    if view not in ('asof','latest'):
        return day
    now=datetime.now(SH) if today is None else today
    current_day=now.date() if isinstance(now,datetime) else now
    if view=='asof' and day<current_day.isoformat():
        return (date.fromisoformat(day)+timedelta(days=1)).isoformat()
    if isinstance(now,datetime) and now.hour<15:
        return now.date().isoformat()
    calendar_day=now.date() if isinstance(now,datetime) else now
    return (calendar_day+timedelta(days=1)).isoformat()


async def history_chart(code, day, view='signal', *, refresh=None, load_evidence=None):
    bar_day=chart_cutoff(day,view)
    async with engine.connect() as c:
        rows = (await c.execute(text("""SELECT trade_date, status, payload, fetched_at FROM wb_evidence
            WHERE api=:api AND trade_date<=:day AND status IN ('ready','local')
            ORDER BY trade_date DESC LIMIT 30"""), {'api':'kline_history:'+code,'day':bar_day})).mappings().all()
    chosen, bars = {}, []
    for row in rows:
        candidate = valid_bars(row['payload'],bar_day)
        if candidate:
            chosen, bars = row, candidate
            break  # one adjustment vintage; never stitch distinct qfq snapshots
    archives = await asyncio.to_thread(legacy_series,code,bar_day)
    from app.services.daily_warehouse import read_series
    unified=await asyncio.to_thread(read_series,code,bar_day)
    if unified:archives.append(unified)
    selected = select_series(bars, archives)
    from app.services.workbench import evidence
    from app.services.enrichment import membership, limit_evidence, daily_coverage, payload
    ev=await (load_evidence or evidence)(day)
    from app.services.market_session import stored_calendar
    calendar=set(await stored_calendar())
    calendar.update(d for r in (payload(ev,'basic_trade_calendar') or [])+(payload(ev,'calendar_previous_year') or [])
                    if (d:=source_date(r)))
    completed=sorted(d for d in calendar if d<bar_day)
    listing=unified.get('listing_date') if unified else None
    coverage=daily_coverage(selected['items'],completed,bar_day,listing_date=listing)
    if refresh and view=='latest' and completed and (selected.get('end')!=completed[-1] or coverage['missing']):
        try:
            updated=await asyncio.wait_for(refresh(code,completed[-1],completed[-500:]),timeout=6)
        except asyncio.TimeoutError:
            updated=None
        if updated:
            archives=[a for a in archives if a.get('key')!='unified']+[updated]
            selected=select_series(bars,archives)
            coverage=daily_coverage(selected['items'],completed,bar_day,listing_date=listing)
    bars=selected['items']
    is_vendor=selected.get('key')=='vendor'
    from app.services.limit_calculation import from_evidence
    limits=limit_evidence(ev,code,day)
    limits['calculated']=from_evidence(ev,code,day,limits.get('upper'))
    return {'view':view,'signal_date':day,'bar_cutoff_exclusive':bar_day,'membership':membership(ev,code),'limits':limits,'coverage':coverage,'items':bars,'status':chosen.get('status','missing') if is_vendor else selected['status'],'fetched_at':chosen.get('fetched_at') if is_vendor else selected.get('fetched_at'),
            'evidence_date':chosen.get('trade_date') if is_vendor else None,'adjustment':selected['adjustment'],
            'start':bars[0]['t'] if bars else None,'end':bars[-1]['t'] if bars else None,
            'count':len(bars),'source_kind':'provider_cache' if is_vendor or selected.get('key')=='unified' else 'managed_history',
            'available_series':sum(bool(a.get('items')) for a in archives)+int(bool(chosen)),
            'note':('后续走势展示至本地最新可用日线；不代表已补齐至今日。' if view=='latest' else '仅展示所选日期之前的日线。')+'行业、涨跌停参考仍对应所选信号日；图表不改变冻结名单或历史策略依据。'}
