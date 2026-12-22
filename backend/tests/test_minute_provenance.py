from datetime import datetime, timedelta
from app.chart_feed.minute_provenance import describe
from app.services.data_evidence import SH


def test_only_consecutive_repeat_marks_an_outage():
    start = datetime(2026,12,10,11,14,tzinfo=SH)
    rows = []
    for i in range(1,16):
        minute = start+timedelta(minutes=i)
        rows.append(dict(minute=minute,source_at=start,quality='repeat',price=9,
                         repeat_lag_seconds=(minute-start).total_seconds()))
    evidence = describe(rows)
    assert evidence['holes'] == [dict(start=rows[0]['minute'].isoformat(),end=rows[-1]['minute'].isoformat(),minutes=15)]
    assert evidence['points'][-1]['bucket']=='2026-12-10 11:30:00'
    assert evidence['points'][-1]['repeat_lag_seconds']==900
    assert not describe([dict(r,quality='backfill',repeat_lag_seconds=0) for r in rows])['holes']


def test_trend_key_is_the_one_minute_close_label():
    """分时轴逐点对齐：backfill/repeat 的 trend_key = 收盘标签（分钟+1），bucket 仍是5分钟。"""
    left = datetime(2026,12,18,9,31,tzinfo=SH)
    row = dict(minute=left,source_at=left+timedelta(minutes=1),quality='backfill',price=12.3,
               repeat_lag_seconds=0,batch_id='youzi1m')
    point = describe([row])['points'][0]
    assert point['trend_key']=='2026-12-18 09:32:00'
    assert point['bucket']=='2026-12-18 09:35:00'
    assert point['fill_source']=='youzi_xmin_1m'
    # repeat 行用采样分钟本身做展示标签
    rep = dict(row,quality='repeat',source_at=left-timedelta(minutes=2),repeat_lag_seconds=120,batch_id='repeat@0931')
    rp = describe([rep])['points'][0]
    assert rp['trend_key']=='2026-12-18 09:31:00'
    assert rp['fill_source'] is None
