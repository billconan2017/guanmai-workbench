"""The offline report must never impute a missing minute from a total."""
from datetime import datetime, timedelta
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.audit_local_minute_gaps import SH, check_native, remaining, symbol, unique


DAY = '2020-10-12'
CODE = '002268'


def repair(**fields):
    row = dict(code=CODE, time=DAY+' 14:03:00', kind='rounded_lots', source='netdisk_zip',
               amount_yuan=321, volume_lots=None, candidate_shares=32)
    return {**row, **fields}


def test_no_guessed_size_or_opening_tick():
    original = {CODE: {'09:30':'netdisk_zip','14:03':'netdisk_zip','14:04':'netdisk_zip'}}
    assert remaining(DAY, original, [repair()], [('920227','09:31')]) == {
        (CODE, '14:03'): ('netdisk_zip','volume_missing'),
        (CODE, '14:04'): ('netdisk_zip','both_missing'),
        ('920227','09:31'): ('absent','bar_missing'),
    }


@pytest.mark.parametrize('fixes', [
    [repair(time='2020-10-13 14:03:00')], [repair(time=DAY+' 12:15:00')],
    [repair(),repair()], [repair(volume_lots=.32)], [repair(source='kline_vip_history')],
    [repair(code='002268.SH')], [repair(amount_yuan=float('nan'))],
])
def test_bad_evidence_aborts(fixes):
    with pytest.raises(ValueError):
        remaining(DAY, {CODE:{'14:03':'netdisk_zip'}}, fixes, [])


def test_different_symbol_not_filled_and_duplicate_keys_fail():
    assert symbol('920227') == '920227.BJ'
    assert remaining(DAY, {CODE:{'14:03':'netdisk_zip'}}, [repair(code='002248')], []) == {
        (CODE,'14:03'): ('netdisk_zip','both_missing')}
    with pytest.raises(ValueError):
        unique([(CODE,{}),(CODE,{})])


def bundle():
    at = datetime(2020,10,12,14,3,tzinfo=SH)
    raw = dict(code=CODE, trade_date=at.date(), minute=at, observed_at=at+timedelta(minutes=7),
               open=10., low=9.9, high=10.1, price=10., source_api='kline_vip_history',
               quality='calibrated', volume_native=100, volume_lots=100, amount=100000)
    window = [dict(code=CODE, date=DAY, time=f'{DAY} 14:0{i}:00', source='netdisk_zip',
                   frequency='1m', open=10., high=10.1, low=9.9, close=10.,
                   volume_lots=100, amount_yuan=100000) for i in range(1,6)]
    packed = window[2]
    target = dict(packed, source='kline_vip_history', volume_lots=None, amount_yuan=None)
    bucket = dict(window[-1], frequency='5m', source='本地归档原生5分钟', volume_lots=500, amount_yuan=500000)
    return [(DAY,CODE,'14:03'),raw,target,packed,bucket,window]


def test_direct_pair_requires_two_sources_and_sane_units():
    args = bundle()
    assert check_native(*args)['result'] == 'verified_pair'
    args[1].update(volume_lots=None, amount=None)
    assert check_native(*args)['result'] == 'unverified_pair'
    args[3]['amount_yuan'] = 80000
    args[4]['amount_yuan'] = 480000
    assert check_native(*args)['result'] == 'amount_outside_ohlc'


@pytest.mark.parametrize('index,field,value', [
    (1,'code','002248'),(1,'source_api','kline_history'),(1,'quality','repeat'),
    (1,'trade_date',DAY),(1,'volume_native',10),(1,'observed_at',datetime(2020,10,12,14,2,tzinfo=SH)),
    (2,'time',DAY+' 14:02:00'),(2,'code','002248'),(2,'volume_lots',1),
    (3,'date','2020-10-13'),(3,'close',9.99),(3,'source','estimated'),
    (4,'code','002248'),(4,'volume_lots',490),(4,'amount_yuan',480000),(4,'high',10.2),
])
def test_cross_symbol_stale_overwrite_and_mismatches_rejected(index,field,value):
    args = bundle()
    args[index][field] = value
    with pytest.raises(ValueError):
        check_native(*args)


def test_no_fill_from_bucket_when_minute_missing():
    args = bundle()
    args[-1].pop(2)
    with pytest.raises(ValueError):
        check_native(*args)
