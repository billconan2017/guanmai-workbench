"""Compatible K-line endpoints, with unadjusted evidence from the native chart warehouses."""
import os
import gzip
import json
import re
from datetime import datetime,timedelta
from pathlib import Path
import pyarrow as pa
from app.chart_feed.store import ParquetStore,_read_file
from app.liangmai.contracts import ENDPOINTS
from app.services.data_evidence import SH, quote_time
from app.liangmai.parsing import records, source_date, number

SAMPLES={'kline_history':('600198.SH','个股历史 K 线'), 'idx_bars_history':('000001.SH','指数历史 K 线')}
LOCAL_READ=frozenset((*SAMPLES,'kline_vip_history','kline_history','market_tick_history'))
COLUMNS={'t':'时间','o':'开盘价','h':'最高价','l':'最低价','c':'收盘价','volume_lots':'已核验成交量（手）','amount_yuan':'成交额（元）'}

def directory(catalog):
    # The public specification uses ts_code where the verified wire contract needs
    # the local symbol name. market_tick_today is retired and no longer rewritten.
    for api,(example,name) in SAMPLES.items():
        meta=ENDPOINTS[api]
        fields=[]
        for key,rule in meta['params'].items():
            sample=example if key in ('full_code','index_full') else '5' if key=='interval' else 48 if key=='lt' else rule.get('default')
            fields.append(dict(name=key,description=key,type=rule['type'],required=rule.get('required',False),
                               enum=rule.get('enum'),format=rule.get('format'),example=sample))
        catalog[api]=dict(api=api,name=name,category=meta['category'],params=fields,fields=COLUMNS,
                          summary='本机已验证的兼容能力；本地查询只读同代码、周期、复权及来源的分时仓',
                          timing='按交易时段',doc=None,compatibility=True)


def warehouse(api):
    root=ParquetStore().root
    return root if api!='idx_bars_history' else Path(os.getenv('GUANMAI_INDEX_BARS_ROOT') or root.parent/'index_bars')


def sample(api):
    # Probe only a named instrument and native resolution. Never count synthetic 5m.
    code=SAMPLES[api][0].split('.')[0]
    root=warehouse(api)
    for path in sorted(root.glob('date=????-??-??/'+code+'-5m.parquet'),reverse=True):
        try:rows,meta=_read_file(path)
        except (OSError,ValueError,KeyError,pa.ArrowInvalid):continue
        count=sum(r.get('source')==api and r.get('date')==path.parent.name[5:] and r.get('code')==code for r in rows)
        stamp=quote_time(meta.get('observed_at'))
        if count and stamp:return dict(status='local',rows_or_keys=count,tested_at=stamp.isoformat(),sample_date=path.parent.name[5:])
    return None


def tick_packets(folder,day,code):
    for path in sorted(folder.glob('[0-9]*.json.gz'),reverse=True):
        try:
            with gzip.open(path,'rt') as handle:
                yield json.load(handle),'native_tick_packet'
        except (OSError,ValueError,EOFError):
            continue
    # This store is keyed by data set + day + exact normalized parameters.
    from app.datahub.service import resource,_read_cache
    key=resource('market_tick_history',day,{'ts_code':code,'trade_date':day})
    cached=_read_cache(key)
    if cached and cached['state']=='ready':
        yield {'dataset':key.name,'source_api':key.name,'params':key.params,'received_at':cached['observed_at'],
               'data':cached['data']},'datahub_exact_packet'


def raw_ticks(params,context_day):
    if set(params)!={'ts_code','trade_date'}:return None
    code=str(params['ts_code']).upper()
    day=source_date(params['trade_date'])
    if not re.fullmatch(r'\d{6}(?:\.(?:SH|SZ|BJ))?',code) or not day or (context_day and day!=context_day):
        return None
    if '.' in code:
        from app.services.quote_calibrate import full_symbol
        if full_symbol(code[:6])!=code:return None
    code=code[:6]
    root=Path(os.environ.get('GUANMAI_HISTORY_REPAIR_ROOT',warehouse('kline_vip_history').parent/'history_repair'))
    folder=root/'raw/market_tick_history'/(day+'_'+day)/code
    for packet,origin in tick_packets(folder,day,code):
        query=packet.get('params',{})
        if packet.get('dataset')!='market_tick_history' or packet.get('source_api')!='market_tick_history':
            continue
        if set(query)!={'ts_code','trade_date'} or str(query['ts_code']).split('.')[0]!=code or source_date(query['trade_date'])!=day:
            continue
        observed=quote_time(packet.get('received_at'))
        if not observed or observed>datetime.now(SH):continue
        raw=records(packet.get('data'))
        points=[]
        first_t=None
        last_t=None
        for r in raw:
            mark=r.get('ts_code') or r.get('dm') or r.get('code')
            d=source_date(r.get('trade_date') or r.get('d') or r.get('t'))
            t=str(r.get('t','')).split()[-1] if r.get('t') else ''
            if len(t)==6 and t.isdigit():t=t[:2]+':'+t[2:4]+':'+t[4:]
            try:at=datetime.fromisoformat(day+'T'+t).replace(tzinfo=SH)
            except ValueError:continue
            if d not in (None,day) or (mark and str(mark).split('.')[0]!=code) or at>observed or (number(r.get('p')) or 0)<=0:
                continue
            first_t=min(first_t,at) if first_t else at
            last_t=max(last_t,at) if last_t else at
            points.append({k:r.get(k) for k in ('d','t','p','v','ts') if k in r})
        if not points:continue
        skipped=len(raw)-len(points)
        return dict(api='market_tick_history',source_api='market_tick_history',params=params,requested_date=day,
                    date_check='verified_receipt',status='partial' if skipped else 'local',receipt_state='partial' if skipped else 'verified',
                    receipt_origin=origin,receipt_at=observed.isoformat(),fetched_at=observed.isoformat(),cache_hit=True,
                    rows=points[:500],total_rows=len(points),truncated=len(points)>500,excluded_rows=skipped,shape_checked=True,
                    first_source_at=first_t.isoformat(),last_source_at=last_t.isoformat(),
                    message='本地原始逐笔收件',scope='保留量脉原始逐笔单位与次序。显示最多500笔。')
    return None


def read(api,params,context_day):
    if api=='market_tick_history':return raw_ticks(params,context_day)
    interval=str(params.get('interval','d'))
    if (api not in LOCAL_READ or interval not in ('1','5') or params.get('cq','n')!='n'
            or (api=='idx_bars_history' and interval!='5')):
        return None
    step=int(interval)
    full=str(params.get('index_full' if api=='idx_bars_history' else 'full_code','')).upper()
    if not re.fullmatch(r'\d{6}(?:\.(?:SZ|SH|BJ))?',full):
        return None
    code=full[:6]
    if api=='idx_bars_history' and full not in {'000001.SH','399001.SZ','399006.SZ'}:
        return None
    if api!='idx_bars_history' and '.' in full:
        from app.services.quote_calibrate import full_symbol
        if full_symbol(code)!=full:return None
    st=str(params.get('st',''));et=str(params.get('et',''))
    if len(st) not in (8,14) or len(et) not in (8,14) or st[:8]!=et[:8]:
        return None
    day=datetime.strptime(st[:8],'%Y%m%d').date().isoformat()
    if context_day and context_day!=day:return None
    path=warehouse(api)/('date='+day)/(code+'-'+interval+'m.parquet')
    try:raw,meta=_read_file(path)
    except (OSError,pa.ArrowInvalid,KeyError,ValueError):return None
    legacy={'idx_bars_history':('idx_bars_history','index_bars_history')}.get(api,(api,))
    present={str(r.get('time'))[11:19]:r for r in raw if r.get('source') in legacy and r.get('code')==code and r.get('date')==day}
    slots=[]
    for hour in (9,13):
        begin=datetime.fromisoformat(day+('T09:30:00' if hour==9 else 'T13:00:00'))
        slots.extend((begin+timedelta(minutes=m)).strftime('%H:%M:%S') for m in range(step,121,step))
    times=[t for t in slots if st.ljust(14,'0')<=st[:8]+t.replace(':','')<=et.ljust(14,'9')]
    limit=int(params.get('lt',500))
    if limit<1:return None
    times=times[-limit:]
    values=[]
    for t in times:
        if t not in present:continue
        row=present[t]
        values.append(dict(t=row['time'],o=row.get('open'),h=row.get('high'),l=row.get('low'),c=row.get('close'),
                           volume_lots=row.get('volume_lots'),amount_yuan=row.get('amount_yuan')))
    if not values:return None
    missing=[t for t in times if t not in present]
    stamp=quote_time(meta.get('observed_at'))
    return dict(api=api,source_api=api,params=params,requested_date=day,date_check='verified_receipt',
                status='partial' if missing else 'local',receipt_state='partial' if missing else 'verified',shape_checked=True,
                receipt_origin='native_chart_partition',receipt_at=stamp.isoformat() if stamp else None,
                fetched_at=stamp.isoformat() if stamp else None,cache_hit=True,rows=values,total_rows=len(values),truncated=False,
                missing_times=missing,scope=f'交易日内已收盘的原生{step}分钟线，不复权；单位见字段名。',message='本地按来源与交易时间核验')
