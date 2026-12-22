from datetime import datetime, timedelta

import pytest

from app.chart_feed import market_minutes
from app.liangmai.bar_units import snapshot_lots
from app.services import minute_bars, period_sources
from app.services.data_evidence import SH

DAY = '2026-12-21'
T = datetime(2026, 12, 21, 14, 20, tzinfo=SH)


def raw(i, *, wan=False, yz=False):
    t=T+timedelta(minutes=i)
    v=100000+i*100
    return dict(trade_date=T.date(), code='000959', minute=t, source_at=t+timedelta(seconds=11),
                observed_at=t+timedelta(seconds=46), price=10., prev_close=10.,
                open=10., high=10., low=10., volume=v/10000 if wan else v, amount=v*1000,
                batch_id=('yz:' if yz else '')+t.strftime('%H%M%S'), quality='ok')


def test_counter_basis_switch_matches_price_curve_and_bar_with_youzi():
    rows=[raw(i,wan=i in (0,1,4),yz=i in (2,3)) for i in range(-1,5)]
    end=T+timedelta(minutes=5)
    one=minute_bars.one_minute_rows(rows,[],DAY,end)
    assert [b['v'] for b in one[1:]]==[100]*5
    bars=minute_bars.aggregate(rows,DAY,end)
    current=period_sources._adjust_sample(bars[-1])
    assert current['v']==500 and current['a']==500000
    assert current['sample_sources']==['market_snapshot_all','market_snapshot_youzi']
    assert current['complete'] and current['price_kind']=='sampled_quote_ohlc'
    points=[market_minutes._chart_row(r,market_minutes.SAMPLE,end) for r in rows]
    curve={p['time'][11:16]:p for p in points}
    market_minutes.sample_counter_volumes(curve)
    assert sum(p['volume_lots'] for p in points[1:])==current['v']
    assert points[3]['source']=='market_snapshot_youzi' and points[3]['open'] is None
    assert rows[1]['volume']==10 and rows[3]['volume']==100200  # no raw writes


def test_unknown_units_missing_inputs_and_rounding_are_not_trade_evidence():
    assert snapshot_lots(10,0,0) is None
    assert snapshot_lots(10,100,2000000) is None
    assert snapshot_lots(10,1,float('inf')) is None
    end=T+timedelta(minutes=5)
    rows=[raw(i,yz=True) for i in range(-1,5)]
    rows[-1]['amount']=None
    assert minute_bars.aggregate(rows,DAY,end)[-1]['v'] is None
    for r in rows:
        r['volume']=100000
    rows[-1]['amount']=100400000
    assert minute_bars.aggregate(rows,DAY,end)[-1]['v'] is None
    assert minute_bars.one_minute_rows(rows,[],DAY,end)[-1]['v'] is None


@pytest.mark.parametrize('field',['observed_at','source_at'])
def test_missing_or_future_evidence_not_completed_by_later_receipt(field):
    end=T+timedelta(minutes=5)
    rows=[raw(i,yz=True) for i in range(-1,5)]
    rows[2][field]=end+timedelta(seconds=1)
    bar=minute_bars.aggregate(rows,DAY,end)[-1]
    assert bar['missing_minutes']==['14:21']
    assert bar['complete']  # 4/5 rule left untouched
    assert not period_sources._adjust_sample(bar)['complete']
