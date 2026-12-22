import sqlite3
from types import SimpleNamespace
from app.services import history_catalog as h


def test_valid_bars_excludes_future_and_invalid():
    rows=[{'t':t,'o':2,'h':3,'l':1,'c':2} for t in ['2026-09-16','2026-09-17','2026-09-18']]
    rows.append({'t':'2026-09-15','o':2,'h':1,'l':1,'c':2})
    assert [r['t'] for r in h.valid_bars(rows,'2026-09-18')]==['2026-09-16','2026-09-17']


def test_archives_remain_separate_and_date_bounded(tmp_path,monkeypatch):
    paths=[]
    for i in range(2):
        path=tmp_path/f'{i}.db';paths.append(str(path))
        with sqlite3.connect(path) as c:
            c.execute('CREATE TABLE stock_daily_kline(code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, source TEXT)')
            c.executemany('INSERT INTO stock_daily_kline VALUES(?,?,?,?,?,?,?)',[
                ('000001.SZ',d,10+i,12,9,11,'test') for d in ['2026-09-17','2026-09-18']])
    monkeypatch.setattr(h,'get_settings',lambda:SimpleNamespace(legacy_market_db=paths[0],legacy_history_archives=paths[1]))
    result=h.legacy_series('000001','2026-09-18')
    assert len(result)==2
    assert all(r['count']==1 and r['end']=='2026-09-17' for r in result)
    assert result[0]['items'][0]['o']==10 and result[1]['items'][0]['o']==11


def test_unified_series_prefers_verified_on_same_date_without_splicing():
    vendor=[{'t':'2026-09-17','c':10}]
    old={'key':'legacy-0','items':[{'t':'2020-01-02','c':2},{'t':'2026-09-17','c':20}], 'end':'2026-09-17'}
    assert h.select_series(vendor,[old])['items']==vendor


def test_unified_series_falls_back_to_freshest_then_longest():
    short={'key':'legacy-0','items':[{'t':'2026-09-17'}], 'end':'2026-09-17'}
    long={'key':'legacy-1','items':[{'t':'2020-01-02'},{'t':'2026-09-17'}], 'end':'2026-09-17'}
    stale={'key':'legacy-2','items':[{}]*10,'end':'2026-09-16'}
    assert h.select_series([], [short,long,stale]) is long
    assert h.select_series([{'t':'2026-09-16'}], [short]) is short
    assert h.select_series([],[])['status']=='missing'


def test_latest_cutoff_only_includes_a_finished_session():
    from datetime import datetime
    from app.services.data_evidence import SH
    morning=datetime(2026,12,9,9,32,tzinfo=SH)
    assert h.chart_cutoff('2026-11-11','latest',morning)=='2026-12-09'
    assert h.chart_cutoff('2026-11-11','latest',morning.replace(hour=15))=='2026-12-10'
    assert h.chart_cutoff('2026-11-11','signal',morning)=='2026-11-11'
