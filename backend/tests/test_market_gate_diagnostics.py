from datetime import datetime, timedelta

from app.services.data_evidence import SH
from app.services.paper_account import market_gate


NOW = datetime(2026, 12, 8, 10, 2, 3, tzinfo=SH)
FETCH = NOW - timedelta(seconds=10, microseconds=7)


def quote(i=1, **fields):
    return {'dm': f'{i:06d}', 't': NOW.isoformat(), 'p':13, 'pc':1, 'v':100, **fields}


def gate(rows, status='ready', stamp=FETCH):
    return market_gate({'market_snapshot_all':dict(status=status,payload=rows,fetched_at=stamp)},NOW)


def test_empty_and_missing_original_timestamp():
    m=gate([], 'error', None)
    assert m['sample']==m['raw_n']==m['stale_n']==m['dropped_no_pc']==0
    assert m['breadth_pct'] is None and m['snapshot_key'] is None and not m['allowed']


def test_retained_expired_quotes_keep_the_exact_archive_identity():
    m=gate([quote(t=(NOW-timedelta(seconds=121)).isoformat())],'local')
    assert m['stale_n']==m['raw_n']==1 and m['sample']==0 and m['dropped_no_pc']==0
    assert m['snapshot_updated_at']==FETCH.isoformat() and m['snapshot_status']=='local'
    assert m['snapshot_key']==f"2026-12-08|{FETCH.isoformat()}|1"


def test_missing_change_and_duplicate_symbol_are_counted_separately():
    m=gate([quote(),quote(t=(NOW-timedelta(seconds=1)).isoformat()),quote(2,pc=None)])
    assert (m['raw_n'],m['stale_n'],m['dropped_no_pc'],m['sample'])==(3,1,1,1)
    assert m['breadth_pct']==100


def test_breadth_is_measured_below_the_absolute_gate():
    m=gate([quote(i,pc=1 if i<200 else -1) for i in range(800)])
    assert m['sample']==800 and m['breadth_pct']==25 and not m['allowed']


def test_youzi_snapshot_fills_missing_liangmai_sample():
    """量脉 502 时市场闸门拿到的 sample=0；柚子全市场快照应能补样本并让闸门通过。"""
    youzi = [dict(quote(i), src='youzi') for i in range(1, 1201)]
    m = market_gate({'market_snapshot_all': dict(status='local', payload=[], fetched_at=FETCH),
                     'market_snapshot_youzi': dict(status='ready', payload=youzi, fetched_at=FETCH)}, NOW)
    assert m['raw_n'] == 0 and m['sample'] == 1200 and m['youzi_sample'] == 1200
    assert m['youzi_raw_n'] == 1200 and m['youzi_updated_at'] == FETCH.isoformat()
    assert m['allowed'] is True and m['breadth_pct'] == 100


def test_liangmai_wins_on_same_code_and_youzi_only_fills_gaps():
    lm = [quote(1, pc=-1), quote(2, pc=-1)]
    yz = [quote(1, pc=5), quote(2, pc=5), quote(3, pc=5)]
    m = market_gate({'market_snapshot_all': dict(status='ready', payload=lm, fetched_at=FETCH),
                     'market_snapshot_youzi': dict(status='ready', payload=yz, fetched_at=FETCH)}, NOW)
    assert m['sample'] == 3 and m['youzi_sample'] == 1 and m['liangmai_sample'] == 2
    assert m['breadth_pct'] == 33.3 and not m['allowed']


def test_expired_youzi_quotes_do_not_count():
    yz = [quote(i, t=(NOW - timedelta(seconds=300)).isoformat()) for i in range(1, 1201)]
    m = market_gate({'market_snapshot_all': dict(status='error', payload=None, fetched_at=None),
                     'market_snapshot_youzi': dict(status='ready', payload=yz, fetched_at=FETCH)}, NOW)
    assert m['sample'] == 0 and m['youzi_sample'] == 0 and m['stale_n'] == 1200
    assert m['reason'] == '全市场快照获取失败，暂停新增买入'


def test_youzi_snapshot_uptime_lag_still_counts_as_fresh():
    """柚子源时间（uptime）实测比拉取时刻晚 30–115 秒：180 秒窗口内仍算有效样本。"""
    lagged = [quote(i, t=(NOW - timedelta(seconds=113)).isoformat()) for i in range(1, 1201)]
    m = market_gate({'market_snapshot_all': dict(status='local', payload=[], fetched_at=FETCH),
                     'market_snapshot_youzi': dict(status='ready', payload=lagged, fetched_at=FETCH)}, NOW)
    assert m['sample'] == 1200 and m['youzi_sample'] == 1200 and m['allowed'] is True
    too_old = [quote(i, t=(NOW - timedelta(seconds=181)).isoformat()) for i in range(1, 1201)]
    m2 = market_gate({'market_snapshot_all': dict(status='local', payload=[], fetched_at=FETCH),
                      'market_snapshot_youzi': dict(status='ready', payload=too_old, fetched_at=FETCH)}, NOW)
    assert m2['sample'] == 0 and m2['youzi_sample'] == 0
