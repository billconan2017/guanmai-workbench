import sqlite3
from app.services import history_index as hi,daily_warehouse as dw

def source(path):
 with sqlite3.connect(path) as c:
  c.execute('CREATE TABLE stock_daily_kline(code TEXT,trade_date TEXT,open REAL,high REAL,low REAL,close REAL)')
  c.executemany('INSERT INTO stock_daily_kline VALUES(?,?,?,?,?,?)',[
   ('000001.SZ','2026-01-05',10,11,9,10),('000001.SZ','2026-01-06',10,11,9,20)])

def test_index_preserves_sources_and_detects_changed_stores(tmp_path,monkeypatch):
 monkeypatch.setattr(hi,'INDEX',tmp_path/'index.db')
 p=tmp_path/'old.db';source(p)
 result=hi.build([p])
 assert result['records']==2 and result['status']=='ready'
 assert hi.candidate_paths('000002',[str(p)])==[]
 assert hi.candidate_paths('000001',[str(p)])==[str(p)]
 with sqlite3.connect(p) as c:c.execute("INSERT INTO stock_daily_kline VALUES('000002.SZ','2026-01-05',10,11,9,10)")
 assert hi.summary()['status']=='stale'
 assert hi.candidate_paths('000002',[str(p)])==[str(p)]

def test_coverage_uses_valid_local_rows_and_does_not_certify_old_adjustments(tmp_path,monkeypatch):
 monkeypatch.setattr(hi,'INDEX',tmp_path/'index.db');monkeypatch.setattr(dw,'ROOT',tmp_path/'daily')
 p=tmp_path/'old.db';source(p);hi.build([p])
 days=['2026-01-05','2026-01-06','2026-01-07']
 r=hi.coverage('000001',days[0],days[-1],days,[str(p)])
 assert r['archive_only_days']==1 and r['verified_days']==0
 assert r['missing']==days[1:] and r['gap_status']=='checked'
 r=hi.coverage('000001',days[0],days[-1],days,[str(tmp_path/'missing.db')])
 assert r['gap_status']=='uncertain' and r['unreadable_sources']==1

def test_confirmed_pre_listing_and_suspension_are_not_fetch_gaps(tmp_path,monkeypatch):
 monkeypatch.setattr(hi,'INDEX',tmp_path/'index.db');monkeypatch.setattr(dw,'ROOT',tmp_path/'daily')
 days=['2026-01-05','2026-01-06']
 dw.persist('301001',*days,{'status':'complete','pre_listing':[days[0]],'suspended':[days[1]]})
 r=hi.coverage('301001',*days,days,[])
 assert r['missing']==[] and r['pre_listing_days']==1 and r['suspended_days']==1 and r['expected']==1
