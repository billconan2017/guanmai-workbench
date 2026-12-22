import asyncio
from datetime import datetime
from multiprocessing import get_context

import pytest

from app.chart_feed.models import BarBatch
from app.chart_feed.provider import LiangmaiProvider
from app.chart_feed.store import ParquetStore
from app.chart_feed.validation import validate_session
from app.services.data_evidence import SH


CODE='600198'
DAY='2026-12-08'
NOW=datetime(2026,12,8,15,1,tzinfo=SH)


def row(hm, *, price=10., amount=1000., freq='1m'):
    return dict(code=CODE,date=DAY,time=f'{DAY} {hm}:00',frequency=freq,source='test',open=price,
                high=price,low=price,close=price,previous_close=9.8,volume_lots=1.,amount_yuan=amount)


def batch(rows, **kw):
    return validate_session(CODE, DAY, rows[0]['frequency'], rows, now=NOW, **kw)


def test_session_grid_and_price_amount_validation():
    sample=batch([row('09:30'), row('09:31',price=11.2,amount=900.), row('09:33'),
                  row('11:31'), row('13:00'),row('13:01',price=float('nan'))])
    assert sample.quality['expected']==241 and sample.quality['observed']==3
    assert sample.rows[1]['cumulative_amount_yuan']==1900.
    assert sample.rows[-1]['cumulative_amount_yuan'] is None
    assert {'off_grid_or_wrong_symbol','invalid_ohlc','price_jump:09:31'} <= set(sample.quality['warnings'])
    assert '09:32' in sample.quality['missing_times'] and '12:00' not in sample.quality['missing_times']
    assert batch([row('09:35',freq='5m')]).quality['expected']==48


def test_cumulative_reset_is_not_a_negative_minute():
    rows=[dict(row(hm),cumulative_amount_yuan=amount,volume_lots=0. if amount==0 else 1.) for hm,amount in
          [('09:30',0),('09:31',1500),('09:32',10),('09:33',20)]]
    result=batch(rows,amount_mode='cumulative')
    assert [b['amount_yuan'] for b in result.rows]==[0,1500,None,10]
    assert result.rows[-1]['cumulative_amount_yuan'] is None
    assert 'cumulative_amount_decreased:09:32' in result.quality['warnings']


def test_duplicate_conflicts_quarantined_and_offgrid_ignored():
    sample=batch([row('09:30'),row('09:30',price=11),row('09:31')])
    assert [r['time'][11:16] for r in sample.rows]==['09:31']
    assert 'conflicting_duplicate' in sample.quality['warnings']


def write_one(args):
    root,minute=args
    return ParquetStore(root).upsert(batch([row(minute)]))


def test_atomic_upsert_repairs_gaps_deduplicates_and_rejects_wrong_code(tmp_path):
    store=ParquetStore(tmp_path)
    assert store.intraday_version(CODE,DAY)==()
    assert not list(tmp_path.iterdir())
    late=batch([row('09:32')])
    assert store.upsert(late)==1 and store.upsert(late)==0
    version=store.intraday_version(CODE,DAY)
    assert store.upsert(late)==0 and store.intraday_version(CODE,DAY)==version
    with get_context('spawn').Pool(2) as pool:
        pool.map(write_one,[(tmp_path,'09:30'),(tmp_path,'09:31')])
    saved=store.read_intraday(CODE,DAY)
    assert len(saved.rows)==3 and saved.rows[-1]['cumulative_amount_yuan']==3000.
    assert saved.rows[-1]['avg_price']==10.
    revised=batch([row('09:31',price=11.,amount=1100.)])
    assert store.upsert(revised)==2
    assert store.read_intraday(CODE,DAY).rows[-1]['cumulative_amount_yuan']==3100.
    with pytest.raises(ValueError):
        store.read_intraday('../x',DAY)
    with pytest.raises(ValueError):
        store.upsert(BarBatch('000001','1m',saved.rows,saved.quality))


def test_frequency_selection_compares_coverage(tmp_path):
    store=ParquetStore(tmp_path)
    store.upsert(batch([row('09:35',freq='5m')]))
    store.upsert(batch([row('09:30'),row('09:31')]))
    assert store.read_intraday(CODE,DAY).frequency=='5m'
    store.upsert(batch([row(f'09:{m}') for m in range(30,36)]))
    assert store.read_intraday(CODE,DAY).frequency=='1m'


def test_adapter_symbol_day_and_independent_prev_close(monkeypatch):
    from app.chart_feed import provider
    async def fetch(code,day,count,*,background):
        assert (code,day,count,background)==(CODE,DAY,1,True)
        return {'status':'ready','days':[{'day':DAY,'interval':1,'volume_unit':'手','amount_unit':'元',
                 'source':'kline_vip_history','previous_close':9.8,
                 'items':[dict(time='09:30',o=10,h=10,l=10,c=10,a=1000,v=1,pc=10000)]}]}
    monkeypatch.setattr(provider.five_day_chart,'load_chart',fetch)
    result=asyncio.run(LiangmaiProvider().get_intraday(CODE,DAY))
    assert result.rows[0]['previous_close']==9.8 and result.rows[0]['volume_lots']==1


def test_daily_raw_unadjusted_closed_exchange_date_and_partition(tmp_path,monkeypatch):
    from app.chart_feed import provider
    async def fetch(api,params,**_):
        assert api=='kline_history' and params['cq']=='n' and params['interval']=='d'
        return {'ok':True,'data':[{'t':DAY,'o':10,'h':10,'l':10,'c':10,'v':100,'a':100000,'pc':9.8,'sf':0}]}
    async def cal():return [DAY]
    monkeypatch.setattr(provider.liangmai,'call',fetch)
    monkeypatch.setattr(provider,'stored_calendar',cal)
    result=asyncio.run(LiangmaiProvider().get_daily(CODE,DAY,DAY))
    assert result.quality['expected']==1 and result.rows[0]['volume_lots']==100
    store=ParquetStore(tmp_path)
    assert store.upsert(result)==1 and store.upsert(result)==0
    assert store.read_daily(CODE,DAY,DAY).rows==result.rows


def test_noop_watermark_preserves_later_warnings_and_good_fields(tmp_path):
    store=ParquetStore(tmp_path)
    good = batch([row('09:30')])
    store.upsert(good)
    thin = batch([dict(row('09:30'),previous_close=None,volume_lots=None,amount_yuan=None)])
    thin.quality.update(observed_at='2026-12-08T15:03:00+08:00', warnings=['conflicting_duplicate'])
    assert store.upsert(thin)==0
    saved=store.read_intraday(CODE,DAY)
    assert 'conflicting_duplicate' in saved.quality['warnings'] and saved.rows[0]['volume_lots']==1
    version=store.intraday_version(CODE,DAY)
    thin.quality.update(observed_at='2026-12-08T15:05:00+08:00')
    assert store.upsert(thin)==0 and store.intraday_version(CODE,DAY)==version
    late = batch([row('09:30',price=11)])
    late.quality.update(observed_at='2026-12-08T15:04:00+08:00')
    assert store.upsert(late)==0 and store.intraday_version(CODE,DAY)==version
    assert store.read_intraday(CODE,DAY).rows[0]['close']==10.


def test_inconsistent_zero_volume_and_positive_amount_cannot_form_vwap():
    sample=batch([dict(row('09:30'),volume_lots=0.),row('09:31')])
    assert sample.rows[0]['volume_lots'] is None and sample.rows[-1]['avg_price'] is None
    assert 'volume_amount_mismatch:09:30' in sample.quality['warnings']


@pytest.mark.parametrize('interval,source,hm,unit,volume',[
    (1,'kline_vip_history','09:30','手',1.),
    (5,'market_bj_kline','09:35','手',1.),
    (1,'kline_vip_history','09:30',None,None),
])
def test_normalize_vendor_session_with_no_adapter_or_network(interval,source,hm,unit,volume):
    from app.chart_feed.liangmai_mapping import normalize_liangmai_session
    from app.market_hours import time_grid
    raw={'status':'ready','days':[dict(day=DAY, interval=interval, source=source,
                  previous_close=9.8, volume_unit=unit, amount_unit='元',
                  items=[dict(time=hm,o=10,h=10,l=10,c=10,a=1000,v=1,pc=300.)])]}
    result=normalize_liangmai_session(CODE,DAY,raw,now=NOW)
    first=result.rows[0]
    assert result.quality['expected']==len(time_grid(interval))
    assert first['volume_lots']==volume and first['previous_close']==9.8 and first['amount_yuan']==1000.
    assert first['source']==source and first['time']==f'{DAY} {hm}:00'
