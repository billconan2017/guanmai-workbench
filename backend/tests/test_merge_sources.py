"""Isolated collector → SQLite publication → derived K-line and trend API."""
from contextlib import closing
import itertools
import json
import sqlite3

import pytest

from app.adapters import liangmai, sina, youzi
from app.chart_feed import market_minutes, local_trend
from app.services import merge_sources as m
from app.services.data_evidence import quote_time

DAY='2026-12-18'
CODE='000837'


def at(hm):
    return quote_time(f'{DAY} {hm}:00')


def make(src='liangmai', price=10, hm='09:31', seen='10:00', **kwargs):
    args=dict(symbol=CODE,ts=at(hm),src=src,fetched_at=at(seen),open=price,high=price,
              low=price,close=price,volume_lots=100,amount_yuan=price*10000)
    args.update(kwargs)
    return m.candle(**args)


def test_no_sources_no_bar():
    assert m.merge_sources([])==(None,[])


@pytest.mark.parametrize('src,expected',[
    (['liangmai'],'liangmai'),(['youzi'],'youzi'),(['sina'],'sina'),
    (['sina','youzi'],'youzi'),(['sina','liangmai'],'liangmai'),
    (['liangmai','youzi','sina'],'liangmai')])
def test_missing_and_coexisting_sources(src,expected):
    for keys in itertools.permutations(src):
        winner,conflicts=m.merge_sources(make(k) for k in keys)
        assert winner['src']==expected and winner['volume_lots']==100
        assert winner['quality']==('ok' if expected=='liangmai' else 'backfill')
        assert conflicts==[]


def test_extensible_priority_excludes_non_minute_sources():
    assert 'fuyao' not in m.SOURCE_PRIORITIES['minute']
    fourth=make('test_feed')
    with pytest.raises(ValueError):
        m.merge_sources([fourth])
    row,_=m.merge_sources([fourth],priority=(*m.SOURCE_PRIORITY,'test_feed'))
    assert row['quality']=='backfill'


@pytest.mark.parametrize('price,changed',[(10.05,False),(9.95,False),(10.0501,True),(9.9499,True)])
def test_conflict_threshold_is_strictly_over_half_percent(price,changed):
    primary=make()
    winner,conflicts=m.merge_sources([make('sina',price),primary])
    assert winner==primary and bool(conflicts)==changed
    if changed:
        assert conflicts[0]['fields']==list(m.PRICES)


def test_any_ohlc_price_can_trigger_conflict():
    _,conflicts=m.merge_sources([make(),make('youzi',high=11)])
    assert conflicts[0]['fields']==['high']


def test_zero_volume_is_not_missing():
    zero=make(volume_lots=0,amount_yuan=0)
    assert m.merge_sources([zero,make('youzi')])[0]['volume_lots']==0
    assert make(volume_lots=None,amount_yuan=None)['volume_lots'] is None


def test_exchange_is_part_of_the_key():
    assert make(symbol='920097')['symbol']=='920097.BJ'
    assert make(symbol='600519')['symbol']=='600519.SH'
    with pytest.raises(ValueError):
        m.merge_sources([make(symbol='000001.SH'),make(symbol='000001.SZ')])


def test_different_minutes_cannot_be_merged():
    with pytest.raises(ValueError):
        m.merge_sources([make(),make('youzi',hm='09:32')])


@pytest.mark.parametrize('bad',[
    {'ts':at('12:30')},{'ts':at('09:30')},{'ts':at('09:32'),'fetched_at':at('09:31')},
    {'high':float('inf')},{'volume_lots':-1},{'low':11},{'adjust':'f'}])
def test_invalid_data_is_not_published(bad):
    with pytest.raises(ValueError):
        make(**bad)


def test_publication_is_idempotent_and_conflict_is_append_only(tmp_path):
    rows=[make('sina'),make('youzi',10.1),make('liangmai',10.1)]
    assert m.fingerprint(DAY,root=tmp_path)==''
    assert m.publish(rows,root=tmp_path)=={'src_liangmai':1}
    version=m.fingerprint(DAY,root=tmp_path)
    assert version
    assert not m.publish([dict(r,fetched_at=at('11:00')) for r in rows],root=tmp_path)
    assert m.fingerprint(DAY,root=tmp_path)==version
    assert m.read_bars(DAY,CODE,root=tmp_path)==[rows[2]]
    with closing(sqlite3.connect(tmp_path/'merge.sqlite3')) as con:
        assert con.execute('SELECT symbol,ts,chosen,rejected FROM data_conflicts').fetchall()==[
            ('000837.SZ', DAY+' 09:31:00','liangmai','sina')]
        for query in ('DELETE FROM data_conflicts',"UPDATE data_conflicts SET fields='x'"):
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(query)


def test_late_source_switch_and_as_of_do_not_leak():
    assert m.publish([make('sina',seen='09:32')])=={'src_sina':1}
    assert m.publish([make('youzi',seen='09:33')])=={'src_youzi':1}
    assert m.publish([make('liangmai',seen='09:34')])=={'src_liangmai':1}
    assert m.publish([make('sina',12,seen='09:35')])=={}
    assert m.read_bars(DAY,as_of=at('09:31'))==[]
    for stamp,src in [('09:32','sina'),('09:33','youzi'),('09:34','liangmai')]:
        assert m.read_bars(DAY,CODE,as_of=at(stamp))[0]['src']==src
    assert m.read_bars(DAY,CODE)[0]['src']=='liangmai'
    assert m.read_bars(DAY,'000837.SH')==[]


def test_current_priority_does_not_depend_on_commit_order():
    m.publish([make('sina',seen='09:34')])
    m.publish([make('youzi',seen='09:34')])
    m.publish([make('liangmai',seen='09:33')])
    assert m.read_bars(DAY,CODE)[0]['src']=='liangmai'
    assert m.read_bars(DAY,CODE,as_of=at('09:34'))[0]['src']=='liangmai'


def test_revision_changes_fingerprint_and_preserves_prior_version():
    m.publish([make()])
    first=m.fingerprint(DAY)
    m.publish([make(price=10.1,seen='10:01')])
    assert first!=m.fingerprint(DAY)
    assert m.read_bars(DAY,CODE,as_of=at('10:00'))[0]['close']==10
    assert m.read_bars(DAY,CODE)[0]['close']==10.1


@pytest.mark.parametrize('labels',[('09:30','09:31'),('09:31','09:32')])
def test_sina_session_label_does_not_duplicate_opening_volume(labels):
    rows=[dict(day=f'{DAY} {hm}:00',open=10,high=10,low=10,close=10,
               volume=v*100,amount=v*1000) for hm,v in zip(labels,[19857,5789])]
    parsed=sina.parse_bars('x=('+json.dumps(rows)+')',CODE,DAY,at('09:35'))
    assert [(r['minute'][11:16],r['volume']) for r in parsed]==[('09:31',19857),('09:32',5789)]


def test_native_adapter_excludes_quotes_wrong_ticker_and_coarse_rows():
    raw=dict(minute=at('09:31').isoformat(), open=10,high=10,low=10,price=10,
             volume_lots=123,amount=123000,source_api='kline_vip_history')
    rows=[raw,dict(raw,frequency='5m'),dict(raw,code='000001'),dict(raw,source_api='market_quote')]
    assert list(liangmai.normalized(CODE,DAY,rows,at('10:00')))==[
        make(volume_lots=123,amount_yuan=123000,source='kline_vip_history')]


async def test_auction_sample_through_publication_derived_and_chart(monkeypatch,tmp_path):
    from app.services import derive
    root=tmp_path/'derived'
    monkeypatch.setenv('GUANMAI_MERGE_ROOT',str(root))
    monkeypatch.setattr(derive,'DERIVED',root)
    monkeypatch.setattr(derive,'WAREHOUSE',tmp_path/'chart_bars')
    (derive.WAREHOUSE/f'date={DAY}').mkdir(parents=True)
    # Reproduce the close-label 000837 case. The two feeds both include
    # the opening auction; the chart must expose only one opening bar.
    raw=[dict(day=f'{DAY} 09:31:00',open=10,high=10,low=10,close=10,
              volume=1985700,amount=19857000)]
    sina_rows=sina.parse_bars('x=('+json.dumps(raw)+')',CODE,DAY,at('09:35'))
    qty=[3093,16710,5678,8257,4744,4838]
    bars=[dict(code=CODE,t=f'{DAY} 09:{i}:00',open=10.1,high=10.1,low=10.1,close=10.1,
               volume=v,amount=v*1010) for i,v in enumerate(qty,30)]
    youzi_rows=youzi.parse_bars(bars,CODE,DAY,at('09:36'))
    assert await m.publish_public('sina',sina.SOURCE_API,{CODE:sina_rows},DAY,at('09:35'))=={'src_sina':1}
    assert await m.publish_public('youzi',youzi.SOURCE_API,{CODE:youzi_rows},DAY,at('09:36'))=={'src_youzi':5}
    assert len(m.read_bars(DAY))==5
    derive.rebuild_day(DAY,('5m',))
    result=derive.read_bars(DAY,'5m',CODE)
    assert len(result)==1 and result[0]['volume']==sum(qty)
    assert result[0]['src']=='youzi' and result[0]['degraded']
    async def empty(*_):
        return []
    monkeypatch.setattr(market_minutes,'_recent',empty)
    monkeypatch.setattr(market_minutes,'_backfill',empty)
    monkeypatch.setattr(market_minutes,'_archives',lambda *_:{})
    now=at('10:00')
    monkeypatch.setattr(market_minutes,'_viewed',empty)
    async def cal(*_):
        return {}
    monkeypatch.setattr(market_minutes.quote_calibrate,'read_minutes',cal)
    chart=(await market_minutes.read_market_minutes(CODE,[DAY],now))[DAY]
    batch=market_minutes.merge_batch(CODE,DAY,None,chart,now)
    items=local_trend._session(DAY,batch)['items']
    assert len(items)==5 and items[0]['src']=='youzi' and items[0]['v']==19803
    assert batch.quality['src_youzi']==5 and batch.quality['src_sina']==0


def test_legacy_marker_shows_current_winner_and_disappears_on_native_arrival():
    from app.chart_feed.minute_provenance import describe,published_fills
    legacy=describe([dict(minute=at('09:30'),source_at=at('09:31'),quality='backfill',
                          price=10,batch_id='sina1m',repeat_lag_seconds=0)])
    new=make('youzi',10.1,source='youzi_xmin_1m')
    visible=published_fills(legacy,[new])['points']
    assert len(visible)==1 and visible[0]['fill_source']=='youzi_xmin_1m' and visible[0]['price']==10.1
    assert not published_fills(legacy,[make()])['points']


def test_auction_volume_is_not_added_to_an_independent_auction_bar():
    from app.chart_feed.models import BarBatch
    auction=dict(code=CODE,date=DAY,time=DAY+' 09:30:00',frequency='1m',source='kline_vip_history',
                 volume_lots=3093,amount_yuan=3093000,previous_close=10,close=10)
    first=market_minutes._merged_row(make('youzi',auction_included=True,volume_lots=19803))
    native=BarBatch(CODE,'1m',[auction],{})
    batch=market_minutes.merge_batch(CODE,DAY,native,{'09:31':first},at('10:00'))
    assert [r['volume_lots'] for r in batch.rows]==[None,19803]
