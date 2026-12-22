"""The chart comparison must isolate source loss from changing sample coverage."""
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
import json
import pytest

DAY='2026-12-18'
CODE='600519'


def stamp(clock):
    return datetime.fromisoformat(DAY+'T'+clock+'+08:00')


@pytest.fixture
def probe(tmp_path,monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart'))
    from scripts import youzi_ab_minutes as mod
    return mod


def public(mod,src,price,seen='09:31:04',label='09:31:00'):
    return mod.merge.candle(symbol=CODE,ts=stamp(label),src=src,fetched_at=stamp(seen),
        open=price,high=price,low=price,close=price,volume_lots=3,amount_yuan=300*price,
        source={'liangmai':'kline_vip_history','youzi':'youzi_xmin_1m','sina':'sina_kline_1m'}[src])


def empty(*args):
    return tuple(defaultdict(list) for _ in range(4))


def test_source_exclusion_before_ranking_and_no_lookahead(probe,monkeypatch):
    monkeypatch.setattr(probe,'_observations',empty)
    probe.merge.publish([public(probe,'youzi',12),public(probe,'sina',11),
                         public(probe,'liangmai',13,'09:31:22')])
    result=probe.sample(None,DAY,stamp('09:31:15'),[CODE,CODE])
    assert result['scope']==1 and result['expected']==1
    assert result['normal']['sources']=={'youzi_xmin_1m':1}
    assert result['no_youzi']['sources']=={'sina_kline_1m':1}
    assert result['strict']['missing']==1 and result['strict']['age_p95_s'] is None
    assert result['delta_no_youzi']['substitutions']==result['delta_no_youzi']['changed_close']==1
    assert result['delta_strict']['examples'][0]['missing']==['09:31']
    after=probe.sample(None,DAY,stamp('09:31:25'),[CODE])
    assert after['normal']==after['strict']==after['no_youzi']
    assert after['strict']['native']==after['strict']['qty_amount']==1
    assert after['youzi_available_points']==after['sina_available_points']==1
    json.dumps(after,allow_nan=False)


def test_mislabeled_provider_payload_never_trusted(probe):
    item=public(probe,'liangmai',11)
    probe.merge.publish([{**item,'source':'youzi_xmin_1m'}])
    diagnostics=Counter()
    versions=probe._versions(DAY,stamp('09:32:02'),[CODE],diagnostics)
    assert not versions and diagnostics['invalid_version']==1


def test_unknown_origin_and_repeat_guard(probe,monkeypatch):
    rows=empty()
    for m,quality,proven in [(30,'ok',True),(31,'ok',False),(32,'repeat',True)]:
        minute=stamp(f'09:{m}:00')
        rows[0][CODE].append(dict(code=CODE,trade_date=minute.date(),minute=minute,
            source_at=minute,observed_at=minute,quality=quality,price=10,prev_close=9,
            amount=1000,volume=1,proven=proven))
    monkeypatch.setattr(probe,'_observations',lambda *args: rows)
    result=probe.sample(None,DAY,stamp('09:32:11'),[CODE])
    assert result['normal']['sampled']==1
    assert result['strict']['points']==0 and result['strict']['opening_0930']==1
    assert result['strict']['qty_amount']==result['normal']['qty_amount']==0
    assert result['delta_no_youzi']['lost_points']==0


def test_verified_quote_beats_public_and_native_beats_sample(probe,monkeypatch):
    rows=empty()
    slot=stamp('09:31:00')
    rows[1][CODE].append(dict(code=CODE,trade_date=slot.date(),quote_at=slot,observed_at=slot,
                             price=10,prev_close=9,source='market_quote_multi'))
    rows[2][CODE].append(dict(code=CODE,t=slot,source_at=slot,observed_at=stamp('09:31:42'),
                             source='kline_history',o=10,h=10,l=10,c=10,v=1,amount=1000,quality='calibrated'))
    monkeypatch.setattr(probe,'_observations',lambda *args: rows)
    probe.merge.publish([public(probe,'youzi',12)])
    result=probe.sample(None,DAY,stamp('09:31:07'),[CODE])
    assert result['normal']==result['strict']
    assert result['strict']['sampled']==1 and result['strict']['qty_amount']==0
    after=probe.sample(None,DAY,stamp('09:31:55'),[CODE])
    assert after['strict']['native']==after['strict']['qty_amount']==1


def test_settled_minute_replaces_only_same_label_sample_on_display(probe):
    bar=public(probe,'youzi',10,'09:31:35')
    old=dict(code=CODE,time=bar['ts'],price_kind='sampled_quote',source='market_snapshot_all')
    prefer=probe.mm.prefer_published_minute
    assert not prefer(old,bar,stamp('09:31:58'))
    assert prefer(old,bar,stamp('09:32:00'))
    for bad in [dict(fetched_at=stamp('09:32:01')),dict(volume_lots=None),dict(amount_yuan=1),
                dict(source='sina'),dict(code='000002'),dict(ts=DAY+' 09:32:00')]:
        assert not prefer(old,{**bar,**bad},stamp('09:32:00'))
    for kind in (probe.mm.CALIBRATED,'trade_aggregate','public_minute'):
        assert not prefer({**old,'price_kind':kind},bar,stamp('09:32:00'))


async def test_matching_alternative_is_chart_only_and_requires_receipt(probe,monkeypatch):
    mm=probe.mm
    primary={**public(probe,'liangmai',10),'volume_lots':None,'amount_yuan':None}
    alt=public(probe,'youzi',10,'09:32:30')
    probe.merge.publish([primary,alt])
    assert probe.merge.read_bars(DAY,CODE,as_of=stamp('09:32:29'),source='youzi')==[]
    async def no_rows(*args):
        return []
    async def no_cal(*args):
        return {}
    for name in ('_recent','_viewed','_backfill'):
        monkeypatch.setattr(mm,name,no_rows)
    monkeypatch.setattr(mm,'_archives',lambda *args:{})
    monkeypatch.setattr(mm.quote_calibrate,'read_minutes',no_cal)
    before=await mm.read_market_minutes(CODE,[DAY],stamp('09:32:29'))
    assert before[DAY]['09:31']['volume_lots'] is None
    after=await mm.read_market_minutes(CODE,[DAY],stamp('09:32:30'))
    shown=after[DAY]['09:31']
    assert (shown['source'],shown['price_kind'],shown['volume_lots'])==('youzi_xmin_1m','public_minute',3)
    assert probe.merge.read_bars(DAY,CODE)[0]['src']=='liangmai'
    assert not mm.prefer_published_minute(mm._merged_row(primary),{**alt,'low':9},stamp('09:33:00'))
    assert not mm.prefer_published_minute(mm._merged_row(public(probe,'liangmai',10)),alt,stamp('09:33:00'))


def test_pg_backfill_source_at_right_edge(probe,monkeypatch):
    rows=empty()
    left=stamp('09:30:00')
    rows[3][CODE].append(dict(code=CODE,trade_date=left.date(),minute=left,
        source_at=stamp('09:31:00'),observed_at=stamp('09:31:03'),open=10,high=10,
        low=10,price=10,volume=1,amount=1000,batch_id='youzi1m'))
    monkeypatch.setattr(probe,'_observations',lambda *args: rows)
    result=probe.sample(None,DAY,stamp('09:31:07'),[CODE])
    assert result['normal']['public']==result['youzi_available_points']==1
    assert result['delta_no_youzi']['lost_points']==result['delta_no_youzi']['lost_qty_amount']==1
    assert result['strict']['points']==0


def test_empty_cutoff_and_invalid_day(probe):
    assert probe.sample(None,DAY,stamp('09:30:59'),[CODE])['status']=='before_first_close'
    assert probe.sample(None,DAY,stamp('09:45:30'),[])['status']=='no_codes'
    with pytest.raises(ValueError):
        probe.sample(None,'2026-12-17',stamp('09:45:30'),[CODE])


def test_latest_floor_snapshot_is_not_completed_ohlcv(probe,monkeypatch):
    rows=empty()
    t=stamp('09:31:08')
    rows[1][CODE].append(dict(code=CODE,trade_date=t.date(),quote_at=t,observed_at=t,
                             price=10,prev_close=9,source='market_quote_multi'))
    monkeypatch.setattr(probe,'_observations',lambda *args: rows)
    result=probe.sample(None,DAY,stamp('09:31:10'),[CODE])['strict']
    assert result['forming_floor_quotes']==result['points']==1
    assert result['age_p95_s']==2 and result['latest_ohlc_at'] is None
    assert result['full_ohlc_codes']==result['qty_amount']==0


def test_parquet_must_have_receipt_and_source_as_of_cutoff(probe,monkeypatch,tmp_path):
    from types import SimpleNamespace
    monkeypatch.setattr(probe,'_observations',empty)
    file=tmp_path/'a.parquet'
    file.touch()
    source=SimpleNamespace(_path=lambda *args:file)
    monkeypatch.setattr(probe,'ParquetStore',lambda:source)
    r=dict(time=DAY+' 09:31:00',code=CODE,date=DAY,frequency='1m',source='kline_vip_history',
           open=10,high=10,low=10,close=10,amount_yuan=1000,volume_lots=1)
    def check(seen,grade='receipt',api='kline_vip_history'):
        monkeypatch.setattr(probe,'_verified_chart',lambda p:([dict(r,source=api)],stamp(seen).isoformat(),grade))
        return probe.sample(None,DAY,stamp('09:32:00'),[CODE])['strict']['native']
    assert check('09:31:12')==1
    assert check('09:31:12','import_time')==check('09:32:01')==check('09:30:59')==0
    assert check('09:31:12',api='netdisk_zip')==check('09:31:12',api='youzi')==0
