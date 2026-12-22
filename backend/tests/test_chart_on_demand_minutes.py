from datetime import datetime

from app.chart_feed.collector import Control
from app.chart_feed.store import ParquetStore
from app.liangmai.minute_windows import fetch_missing_minutes
from app.services.data_evidence import SH
from app.services.five_day_chart import _known_minute_windows, _publish_minute_window

DAY='2026-12-08'
CODE='688981'

def source(day,time,code,price=10):
    return dict(t=day+' '+time+':00',code=code,o=price,h=price,l=price,c=price,v=5,a=500*price)

async def test_sparse_cold_stock_fills_exact_date_then_reads_locally(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path))
    windows = {DAY:{'09:30','09:31','10:30','13:01'}}
    calls=[]
    async def pull(api,params,ttl):
        assert api=='kline_vip_history' and params['full_code']==CODE+'.SH'
        calls.append((params['st'][8:],params['et'][8:],params['lt']))
        return dict(ok=True,data=[
            source(DAY,'09:31',CODE),source(DAY,'10:30',CODE),source(DAY,'13:01',CODE),
            source(DAY,'09:30',CODE),source(DAY,'09:31','000001'),source('2026-12-09','09:31',CODE)])
    async def save(day,rows):
        _publish_minute_window(CODE,day,rows)
    rows=await fetch_missing_minutes(pull,CODE+'.SH',windows,'20261208150000',30,publish=save)
    assert len(rows)==4 and sorted(r['t'][11:16] for r in rows)==sorted(windows[DAY])
    assert calls==[('093100','103000',60),('130100','130100',1),('093000','093000',1)]
    known,missing=_known_minute_windows(CODE,windows)
    assert len(known)==4 and not missing
    assert _known_minute_windows('000001',windows)==([],windows)
    assert not await fetch_missing_minutes(pull,CODE+'.SH',missing,'20261208150000',30)
    assert len(calls)==3
    assert ParquetStore().read_frequency(CODE,DAY,'1m')[0]['source']=='kline_vip_history'

async def test_minute_capture_cuts_off_at_source_time_and_rejects_conflicts():
    calls=[]
    async def pull(api,p,ttl):
        calls.append((p['st'],p['et']))
        return dict(ok=True,data=[source(DAY,'10:12',CODE),source(DAY,'10:12',CODE,11),
                                  source(DAY,'10:13',CODE),{**source(DAY,'10:11',CODE),'cq':'f'}])
    got=await fetch_missing_minutes(pull,CODE+'.SH',{DAY:{'10:11','10:12','10:13','13:02'}},'20261208101200',30)
    assert not got and calls==[('20261208101100','20261208101200')]

def test_replay_switches_stock_and_day_without_scheduling_displayed_fallback(tmp_path):
    control=Control(tmp_path)
    now=datetime(2026,12,11,10,30,tzinfo=SH)
    for code,day in [(CODE,DAY),('920002',DAY),(CODE,'2026-12-07'),(CODE,DAY)]:
        assert control.queue_chart_gap(code,day,now.timestamp())['state']=='queued'
    with control.connect() as db:
        rows=db.execute('select code,day from watches').fetchall()
    assert set(rows)=={(CODE,DAY),('920002',DAY),(CODE,'2026-12-07')}
