from app.services.archive_minutes import normalize

def row(time,price=10,amount=10000,volume=10):
 return {'trade_date':'2026-05-18','code':'000001.SZ','time':time,'open':price,'high':price,'low':price,'close':price,'volume':volume,'amount':amount,'avg':price}

def test_old_placeholder_average_is_rebuilt_only_with_consistent_units():
 r=normalize([row('09:30'),row('09:31',price=11,amount=11000)],'000001','2026-05-18')
 assert r['volume_scale']==100 and r['items'][1]['avg']==10.5
 r=normalize([row('09:30',amount=1)],'000001','2026-05-18')
 assert r['items'][0]['avg'] is None

def test_missing_minutes_wrong_dates_and_duplicate_conflicts_do_not_pass():
 r=normalize([row('09:30'),row('09:32')],'000001','2026-05-18')
 assert r['items'][-1]['avg'] is None
 assert normalize([row('09:30')],'000001','2026-05-19')['items']==[]
 assert normalize([row('09:30'),row('09:30',price=11,amount=11000)],'000001','2026-05-18')['duplicate_conflict']

def test_zip_parquet_crosscheck_rejects_conflicting_prices(tmp_path):
 import csv,io,zipfile
 import pyarrow as pa
 import pyarrow.parquet as pq
 from app.services.archive_minutes import ArchiveMinutes
 archive=tmp_path/'archive';hot=tmp_path/'hot';day='2026-05-18'
 zpath=archive/'A股分钟数据/A股_分时数据_沪深/1分钟_按月归档/2026-05/20260518_1min.zip';zpath.parent.mkdir(parents=True)
 rows=[row('09:30'),row('09:31')];s=io.StringIO();w=csv.DictWriter(s,fieldnames=rows[0].keys());w.writeheader();w.writerows(rows)
 with zipfile.ZipFile(zpath,'w') as z:z.writestr('sz000001.csv',s.getvalue())
 ppath=hot/'period=1/trade_date=2026-05-18/part.parquet';ppath.parent.mkdir(parents=True)
 pq.write_table(pa.Table.from_pylist(rows),ppath)
 a=ArchiveMinutes(archive,hot)
 assert a.day(day,['000001'])['000001']['crosscheck']=='matched'
 rows[1]=row('09:31',11,11000);pq.write_table(pa.Table.from_pylist(rows),ppath)
 r=a.day(day,['000001'])['000001'];assert r['status']=='conflict' and not r['items']
