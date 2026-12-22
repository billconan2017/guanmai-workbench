"""Read-only point-in-time reconciliation of snapshot and native five-minute bars for one audited round."""
import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import json
from pathlib import Path
from statistics import median

import pyarrow.parquet as pq
from sqlalchemy import text

from app.database import engine
from app.liangmai.bar_units import verified_lots
from app.liangmai.parsing import number, records
from app.market_hours import time_grid
from app.services.data_evidence import SH, quote_time
from app.services.minute_bars import aggregate

# The paper_live_minute capture can merge two native unadjusted Liangmai 5m calls.
ORIGINS = {
    'paper_morning_minute':'kline_history', 'intraday_5':'kline_history', 'minute_5':'kline_history',
    'paper_live_minute':'kline_history/kline_latest', 'chart_native_5':'market_bj_kline',
    'chart_intraday_5':None,   # This key may contain mixed rows; check its row-level provenance.
}
KEYS = ('o','h','l','c','v','a')
GRID = set(time_grid(5))


def check_native(code, raw, capture, prefix, at):
    stamp = quote_time(raw.get('t'))
    if not stamp or not (stamp.date()==capture.date()==at.date() and stamp<=capture<=at):
        return None
    if stamp.strftime('%H:%M') not in GRID or stamp.second or stamp.microsecond:
        return None
    if any(raw.get(key) is not None and str(raw[key]).split('.')[0]!=code
           for key in ('code','symbol','full_code','dm')):
        return None
    provider = raw.get('source_api') or ORIGINS[prefix]
    if provider not in {'kline_history','kline_history/kline_latest','market_bj_kline'}:
        return None
    if raw.get('sf') not in (None,0,'0') or raw.get('cq','n')!='n':
        return None
    values = {key:number(raw.get(key)) for key in KEYS}
    if any(v is None or v<=0 for v in values.values()):
        return None
    if not values['l'] <= min(values['o'],values['c']) <= max(values['o'],values['c']) <= values['h']:
        return None
    if not verified_lots([values]):
        return None
    return stamp, dict(**values,data_source=prefix,source_api=provider,
                       source_at=stamp.isoformat(),observed_at=capture.isoformat())


def unit_comparison(sampled, official):
    if not all((sampled.get(k) or 0)>0 for k in ('v','amount')):
        return None
    native_vwap=official['a']/(official['v']*100)
    if native_vwap<=0:
        return None
    raw_as_lots=sampled['amount']/(100*sampled['v'])
    # These are independent measurements. A snapshot counter delta can start/end a
    # few seconds earlier than the native bar; its volume need not equal the exchange bar.
    return {'native_v':official['v'],'native_a':official['a'],'native_vwap_lots':round(native_vwap,4),
            'snapshot_delta_v':sampled['v'],'snapshot_delta_a':sampled['amount'],
            'snapshot_vwap_if_lots':round(raw_as_lots,4),'snapshot_vwap_if_10k_lots':round(raw_as_lots/10000,4),
            'implied_raw_multiplier_vs_lots':round(raw_as_lots/native_vwap,2),
            'snapshot_missing_minutes':sampled['missing_minutes']}


def file_inventory(root, day, at):
    files=[]
    for p in sorted((root/'chart_bars'/('date='+day)).glob('*.parquet')):
        pf=pq.ParquetFile(p)
        quality=json.loads((pf.schema_arrow.metadata or {}).get(b'chart_quality',b'{}'))
        capture=quote_time(quality.get('observed_at'))
        table=pf.read(columns=['code','date','frequency','source','time'])
        times=table.column('time').to_pylist()
        files.append({'name':p.name, 'source':sorted(set(table.column('source').to_pylist())),
                      'rows':len(times),'first':min(times,default=None),'last':max(times,default=None),
                      'observed_at':capture,'provable_at_cutoff':bool(capture and capture<=at)})
    return {'files':files,'period_5m_partitions':[str(p.relative_to(root)) for p in sorted((root/'chart_period').glob('*/5m/anchor='+day+'.parquet'))]}


async def audit(day, clock, root):
    early=quote_time(day+' '+clock)
    async with engine.begin() as conn:
        await conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        audits=(await conn.execute(text("""
          SELECT id,payload FROM wb_sim_audit WHERE day=:day
            AND (payload->>'asof')::timestamptz >= :start AND (payload->>'asof')::timestamptz < :stop
            AND jsonb_path_exists(payload,'$.decisions[*].signal_id') ORDER BY id
        """),{'day':day,'start':early,'stop':early+timedelta(seconds=1)})).mappings().all()
        if len(audits)!=1:
            raise ValueError(f'Expected one recorded round in this second; found {len(audits)}')
        at=quote_time(audits[0]['payload']['asof'])
        codes={d['code']:d.get('name') for d in audits[0]['payload']['decisions'] if d.get('signal_id') is not None}
        keys=[f'{src}:{code}' for src in ORIGINS for code in codes]
        seen=(await conn.execute(text("""
          SELECT id,api,payload,fetched_at FROM wb_evidence_history
          WHERE trade_date=:day AND api=ANY(CAST(:keys AS text[])) AND status='ready' AND fetched_at<=:at
          ORDER BY fetched_at,id
        """),{'day':day,'keys':keys,'at':at})).mappings().all()
        samples=(await conn.execute(text("""
          SELECT code,minute,open,high,low,price,volume,amount,source_at,observed_at,quality FROM wb_market_minute
          WHERE trade_date=:day AND code=ANY(CAST(:codes AS varchar[])) AND source_at<=:at AND observed_at<=:at
          ORDER BY code,minute
        """),{'day':at.date(),'codes':list(codes),'at':at})).mappings().all()
        inventory=(await conn.execute(text("""
          SELECT split_part(api,':',1) AS source,count(*) AS ready_batches,count(distinct api) AS symbols,
            count(*) FILTER(WHERE fetched_at<=:at) AS batches_visible_at_round,
            min(fetched_at) AS first, max(fetched_at) AS last
          FROM wb_evidence_history WHERE trade_date=:day AND status='ready'
            AND split_part(api,':',1)=ANY(CAST(:keys AS text[]))
          GROUP BY 1 ORDER BY 1
        """),{'day':day,'keys':[*ORIGINS,'chart_intraday_1'],'at':at})).mappings().all()

    snapshots=defaultdict(list)
    for row in samples:snapshots[row['code']].append(row)
    observations=defaultdict(list)
    for dataset in seen:
        prefix,code=dataset['api'].split(':')
        capture=quote_time(dataset['fetched_at'])
        for row in records(dataset['payload']):
            checked=check_native(code,row,capture,prefix,at)
            if checked:
                stamp,bar=checked
                observations[code,stamp].append(dict(**bar,evidence_id=dataset['id']))
    ends=[quote_time(day+' '+hm) for hm in time_grid(5) if quote_time(day+' '+hm)<=at][-4:]
    totals=Counter()
    detail=[]; overlaps=[]
    for code,name in codes.items():
        snap={quote_time(b['t']):b for b in aggregate(snapshots[code],day,at)}
        cells=[]
        for end in ends:
            batch=observations.get((code,end),[])
            # Use the latest already received record from each source to detect disagreements.
            latest={item['data_source']:item for item in batch}
            unique={tuple(r[k] for k in KEYS) for r in latest.values()}
            sampled=snap.get(end)
            ok=bool(sampled and sampled['quality']=='ok' and sampled['v'] is not None)
            native=batch[-1] if len(unique)==1 else None
            decision='snapshot' if ok else ('native' if native else ('conflict' if unique else 'missing'))
            totals[decision]+=1
            cells.append({'end':end.strftime('%H:%M'),'selectable':decision,
                          'snapshot_missing':sampled['missing_minutes'] if sampled else 'all',
                          'native_sources':sorted(latest),'native_earliest_at':batch[0]['observed_at'] if batch else None,
                          'native':native})
            if sampled and native:
                comparison=unit_comparison(sampled,native)
                if comparison: overlaps.append(dict(code=code,bucket=end.strftime('%H:%M'),**comparison))
        detail.append({'code':code,'name':name,'buckets':cells,'remaining_gaps':[r['end'] for r in cells if r['selectable'] in ('missing','conflict')]})
    ratios=[r['implied_raw_multiplier_vs_lots'] for r in overlaps]
    return {'audit_id':audits[0]['id'],'as_of':at,'code_count':len(codes),
            'bucket_ends':[e.strftime('%H:%M') for e in ends],
            'selection':'以当时已接收的最后一份来源版本核对。任意两来源 OHLCV/额不一致时列为冲突，不用于补根。',
            'producer_contracts':ORIGINS,
            'counts':dict(totals),'codes_with_four_supported_bars':sum(not c['remaining_gaps'] and len(c['buckets'])==4 for c in detail),
            'stocks':detail,'volume_units':{'native_probe':'a/(100*v) within source low/high with lot rounding',
                'native_accepted_unit':'手 (100股)',
                'snapshot_unit':'原始价格/金额/成交量量纲用同股同桶交叉核对。两源不直接比较成交量。',
                'documentation':{'date':'2026-12-09','provider':'量脉本地缓存的正式 OpenAPI',
                    'market_snapshot_all':{'v':'成交量（手）','cje':'成交额（元）'},
                    'kline_history':{'v':'成交量（未注明单位）','a':'成交额（未注明单位）'}},
                'sample_note':'成交额使用同源区间实测，两端采样时刻不必与交易所精确收盘瞬间相同。',
                'matched_buckets':len(overlaps),'min_implied_multiplier':min(ratios,default=None),
                'median_implied_multiplier':median(ratios) if ratios else None,'max_implied_multiplier':max(ratios,default=None),
                'comparisons':overlaps},'current_local_inventory':[dict(r) for r in inventory],
            'chart_warehouse':file_inventory(root,day,at)}


if __name__=='__main__':
    args=argparse.ArgumentParser(description=__doc__)
    args.add_argument('day');args.add_argument('--round',required=True)
    args.add_argument('--warehouse',type=Path,default=Path.home()/'.local/share/guanmai/warehouse')
    args.add_argument('--output',required=True,type=Path)
    conf=args.parse_args()
    async def main():
        try:
            result=await audit(conf.day,conf.round,conf.warehouse)
            conf.output.write_text(json.dumps(result,ensure_ascii=False,indent=2,default=lambda x:x.astimezone(SH).isoformat()))
            print(json.dumps({k:result[k] for k in ('audit_id','code_count','counts','codes_with_four_supported_bars')},ensure_ascii=False))
            print('matched volume windows',result['volume_units']['matched_buckets'],
                  'median implied factor',result['volume_units']['median_implied_multiplier'])
        finally:await engine.dispose()
    asyncio.run(main())
