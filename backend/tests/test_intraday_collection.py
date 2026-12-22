"""Regression: live intraday must initialize evidence before looking up yesterday's close."""
import os
import pytest
from datetime import datetime
from sqlalchemy import text
from app.services import workbench as wb
from app.database import engine
from app.services.data_evidence import SH

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='disposable database only')
async def test_live_intraday_fetches_missing_previous_close(monkeypatch):
 calls=[]
 async def call(api,params,ttl=0):
  calls.append(api)
  return {'ok':True,'data':{'yc':10,'p':11} if api=='market_quote' else []}
 monkeypatch.setattr(wb.liangmai,'call',call)
 day=datetime.now(SH).date().isoformat()
 try:
  async with engine.begin() as c:
   await c.execute(text("INSERT INTO wb_jobs(id,status,stage,trade_date,total) VALUES('intraday-regression','running','intraday',:d,0)"),{'d':day})
  await wb.collect('intraday-regression',day,'intraday',['000001'])
  assert calls==['kline_history','market_quote']
  async with engine.connect() as c:
   assert (await c.execute(text("SELECT status FROM wb_jobs WHERE id='intraday-regression'"))).scalar()=='done'
 finally:await engine.dispose()
