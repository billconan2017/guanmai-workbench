"""Read exact local evidence, then a persisted result, then register a durable gap."""
import asyncio
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re

from sqlalchemy import text

from app.chart_feed.market_snapshots import archive_store as snapshot_store
from app.chart_feed.models import check_day
from app.chart_feed.period_store import _replacement
from app.database import engine
from app.liangmai.contracts import ENDPOINTS, prepare
from app.liangmai.parsing import number, records, source_date
from app.services.data_evidence import SH
from app.services.market_panels import CAPITAL_RATE, PANEL_SOURCES, qualified_source

HISTORY = frozenset({'kline_history','kline_vip_history','lhb_daily','auction_morning_sector_pro',
                     'flow_stock_history','market_tick_history',
                     *(k for k,v in ENDPOINTS.items() if k.startswith('stockpool_')
                       and v['params'].get('trade_date',{}).get('required'))})
ARCHIVE_ONLY = frozenset({'flow_sector_map','flow_csrc_industry','flow_main_inflow_rank',CAPITAL_RATE,
                          'anomaly_emotion_cycle',
                          'anomaly_popularity_rank','lhb_daily_detail','market_bj_kline',
                          # No trade-date parameter: the requested supplier day can only
                          # be proved by the date carried inside each returned row.
                          'lhb_stock_stat','lhb_institution_track','lhb_institution_detail'})
PANEL_OF = {api:name for name,apis in PANEL_SOURCES.items() for api in apis}
PANEL_OF[CAPITAL_RATE] = 'capital-flow'
SYMBOL_HISTORY = {'kline_history','kline_vip_history','flow_stock_history','market_tick_history'}
DATE_FIELD = {'lhb_daily':'date','auction_morning_sector_pro':'tradeDate',
              'market_tick_history':'trade_date', **{k:'trade_date' for k in HISTORY if k.startswith('stockpool_')}}


class IncompleteHistory(ValueError):
    """Valid subset was published but the requested window needs a later retry."""


@dataclass(frozen=True)
class Resource:
    name: str
    day: str
    params: dict

    @property
    def key(self):
        return json.dumps([self.day,self.params],ensure_ascii=True,sort_keys=True,separators=(',',':'))


def resource(dataset, day, params):
    if dataset not in HISTORY | ARCHIVE_ONLY:
        raise ValueError('该数据集未登记')
    day = check_day(day.isoformat() if type(day) is date else day)
    wire = dict(params)
    if any(key in wire for key in ('token','api')):
        raise ValueError('业务参数不能包含凭证或接口名')
    field = DATE_FIELD.get(dataset)
    if field:
        wire.setdefault(field,day)
        if source_date(wire[field]) != day:
            raise ValueError('请求日期与本地归档日期不一致')
    if dataset in ('flow_stock_history','kline_history','kline_vip_history','market_bj_kline'):
        wire.setdefault('et',day.replace('-',''))
        if 'st' not in wire and 'lt' not in wire:
            wire['st'] = day.replace('-','')
        if source_date(wire['et']) != day:
            raise ValueError('区间终止日期与本地归档日期不一致')
    if dataset in ('kline_history','kline_vip_history','market_bj_kline'):
        wire.setdefault('interval','d')
        wire.setdefault('cq','n')
    _,wire = prepare(dataset,wire)
    for key in ('ts_code','full_code'):
        if key in wire:
            value = str(wire[key]).upper()
            if not re.fullmatch(r'\d{6}(?:\.(?:SH|SZ|BJ))?',value,re.ASCII):
                raise ValueError('股票代码无效')
            wire[key] = value.split('.')[0] if key == 'ts_code' else value
    return Resource(dataset,day,wire)


def _directory(r):
    root = Path(os.environ.get('GUANMAI_DATAHUB_CACHE_ROOT',Path.home()/'.local/share/guanmai/warehouse/datahub'))
    return root / r.name / r.day


def _path(r):
    return _directory(r) / (hashlib.sha256(r.key.encode()).hexdigest()+'.json')


def _read_cache(r):
    try:
        record = json.loads(_path(r).read_bytes())
        if (record['version'] == 1 and record['key'] == r.key and record['dataset'] == r.name
                and record['data'] and datetime.fromisoformat(record['observed_at']).tzinfo):
            return record
    except (FileNotFoundError,ValueError,TypeError,KeyError):
        pass
    return None


def write_cache(r, data, state='ready', observed_at=None):
    stamp = observed_at or datetime.now(SH).isoformat()
    path = _path(r)
    path.parent.mkdir(parents=True,exist_ok=True)
    body = {'version':1,'key':r.key,'dataset':r.name,'observed_at':stamp,'data':data,'state':state}
    with _replacement(path) as out:
        out.write(json.dumps(body,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode())
    return body


def verified(r, payload, stamp):
    """Exact-day panel validation; keyed series additionally require symbol and date concordance."""
    if r.name in PANEL_OF or r.name.startswith('stockpool_'):
        return qualified_source(r.name,payload,r.day,stamp)
    rows = records(payload)
    if r.name not in SYMBOL_HISTORY:
        # Unscoped current-only archives must identify the requested session.
        return [x for x in rows if source_date(x.get('date') or x.get('trade_date') or x.get('t'))==r.day] or None
    symbol = (r.params.get('ts_code') or r.params.get('full_code')).split('.')[0]
    result = []
    for row in rows:
        marker = row.get('ts_code') or row.get('dm') or row.get('full_code') or row.get('code')
        if marker and str(marker).split('.')[0] != symbol:
            continue
        t = str(row.get('t') or row.get('trade_time') or row.get('time') or '')
        d = source_date(row.get('trade_date') or row.get('d') or t)
        if r.name == 'market_tick_history':
            # Many historical tick rows have only a time. Their explicit, required
            # trade_date + ts_code request binds the payload to this stock/session.
            if d and d!=r.day:
                continue
            if not d and not re.fullmatch(r'\d{2}:\d{2}:\d{2}(?:\.\d+)?',t):
                continue
            if (number(row.get('p',row.get('price'))) or 0)<=0:
                continue
        else:
            start = source_date(r.params.get('st')) or '0001-01-01'
            if not d or not start <= d <= r.day:
                continue
            if r.name in ('kline_history','kline_vip_history'):
                o,h,l,c = (number(row.get(k)) for k in ('o','h','l','c'))
                if None in (o,h,l,c) or not 0<l<=min(o,c)<=max(o,c)<=h:
                    continue
                if r.params['interval'].isdigit():
                    row_time = re.sub(r'[- :T]','',t)[:14]
                    if len(row_time)==12:
                        row_time+='00'
                    start_time = str(r.params.get('st','')).ljust(14,'0')
                    end_time = str(r.params['et']).ljust(14,'9')
                    if not row_time.isdigit() or len(row_time)!=14 or not start_time<=row_time<=end_time:
                        continue
        result.append(row)
    return result or None


async def _archived(r):
    # A (name,day) partition does not encode an individual instrument or range.
    # Symbol/range archives must be looked up by the complete canonical key.
    if r.name in SYMBOL_HISTORY or r.name=='market_bj_kline' or (r.name not in DATE_FIELD and r.params):
        return None
    if r.name in PANEL_OF:
        snapshot = await asyncio.to_thread(snapshot_store.read,PANEL_OF[r.name],r.day)
        if snapshot and r.name in snapshot.sources:
            payload,stamp = snapshot.sources[r.name]
            data = verified(r,payload,stamp)
            if data:
                return dict(data=data,observed_at=str(stamp),source='warehouse')
    async with engine.connect() as conn:
        row = (await conn.execute(text("""SELECT payload,fetched_at FROM wb_evidence
              WHERE api=:name AND trade_date=:day AND status IN ('ready','local')"""),
              dict(name=r.name,day=r.day))).first()
    if row and (data := verified(r,row.payload,row.fetched_at)):
        return dict(data=data,observed_at=row.fetched_at.isoformat(),source='warehouse')
    return None



async def _local(r):
    found = await _archived(r)
    if found is None:
        cached = await asyncio.to_thread(_read_cache,r)
        if cached and cached.get('state') in ('ready','partial'):
            found = dict(data=cached['data'],observed_at=cached['observed_at'],source='cache',status=cached['state'])
    if found:
        return dict(dataset=r.name,day=r.day,backfillable=r.name in HISTORY,**{'status':'ready',**found})
    return None


async def peek(dataset, *, day, **params):
    """Read-only, even on a miss. Caller may then register a gap via get()."""
    return await _local(resource(dataset,day,params))


async def _gap(r):
    bind = dict(dataset=r.name,key=r.key)
    select = text('SELECT reason,backfillable,available_from,next_retry FROM data_gaps WHERE dataset=:dataset AND key=:key')
    async with engine.begin() as conn:
        existing = (await conn.execute(select,bind)).mappings().first()
        if existing is None:
            start = None
            if r.name in PANEL_OF:
                coverage = await asyncio.to_thread(snapshot_store.coverage,PANEL_OF[r.name])
                start = date.fromisoformat(coverage[r.name]) if coverage.get(r.name) else None
            can_fill = r.name in HISTORY
            reason = '本地缺少已核验数据，待后台补采' if can_fill else '仅支持本地归档，历史缺口不回源'
            await conn.execute(text("""INSERT INTO data_gaps
                (dataset,key,reason,backfillable,available_from,next_retry)
                VALUES(:dataset,:key,:reason,:fill,:start,CASE WHEN :fill THEN now() ELSE NULL END)
                ON CONFLICT(dataset,key) DO NOTHING"""),dict(**bind,reason=reason,fill=can_fill,start=start))
            existing = (await conn.execute(select,bind)).mappings().one()
    return dict(dataset=r.name,day=r.day,data=None,status='missing',source='gap',
                reason=existing['reason'],backfillable=existing['backfillable'],
                available_from=existing['available_from'].isoformat() if existing['available_from'] else None,
                next_retry=existing['next_retry'].isoformat() if existing['next_retry'] else None)


async def get(dataset, *, day, refresh=False, **params):
    """Ordinary reads never start a gateway call, background task, or scheduler."""
    r = resource(dataset,day,params)
    ready = await _local(r)
    if ready and ready['status']=='ready':
        return ready
    missing = await _gap(r)
    if refresh and missing['backfillable']:
        from .backfill import run_once
        await run_once(target=r)
        return await _local(r) or await _gap(r)
    return {**missing,**ready} if ready else missing
