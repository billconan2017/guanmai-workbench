"""Read-only inventory of the managed stores; never exposes connection credentials."""
import asyncio,json,sqlite3
from pathlib import Path
from sqlalchemy import text
from app.database import engine
from app.services.daily_warehouse import ROOT

def local_inventory():
 from app.services.history_index import summary
 base=ROOT.parent
 daily=ROOT/'daily_unified.sqlite3'
 symbols=0;coverage_end=None
 if daily.exists():
  with sqlite3.connect(daily.resolve().as_uri()+'?mode=ro',uri=True,timeout=5) as c:
   symbols=c.execute('SELECT count(*) FROM series').fetchone()[0]
   coverage_end=c.execute('SELECT max(end) FROM checks').fetchone()[0]
 backups=[]
 for p in (base/'backups').glob('*/manifest.json'):
  try:
   d=json.loads(p.read_text())
   if d.get('validated'):backups.append({'created_at':d.get('created_at'),'path':str(p.parent)})
  except (OSError,ValueError):continue
 latest=max(backups,key=lambda r:r['created_at'] or '',default=None)
 return {'management_root':str(base/'management'),'symbols':symbols,'daily_bytes':daily.stat().st_size if daily.exists() else 0,'historical':summary(),'coverage_end':coverage_end,
         'trade_ledger_present':(base/'legacy/portfolio.db').is_file(),'latest_backup':latest,
         'note':'统一管理入口已建立；底层数据库保留现有位置，归档尚未全部合库。'}

async def report():
 result=await asyncio.to_thread(local_inventory)
 try:
  async with engine.connect() as db:
   result['business_bytes']=(await db.execute(text('SELECT pg_database_size(current_database())'))).scalar()
  result['business_status']='ready'
 except Exception:
  result['business_status']='unavailable'
 return result
