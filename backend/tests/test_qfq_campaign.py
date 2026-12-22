from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from app.services import daily_warehouse as daily, qfq_archive
from app.services.data_evidence import SH


async def test_volume_limited_multiyear_campaign_resumes_without_duplicate_transport(tmp_path,monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/'scripts'))
    import rebuild_qfq_history as worker
    from app.services import quote_calibrate
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return datetime(2026,12,11,16,0,tzinfo=SH)
    monkeypatch.setattr(worker,'datetime',Clock)
    monkeypatch.setattr(worker,'daily_history_active',lambda:False)
    monkeypatch.setenv('GUANMAI_DAILY_CSV_ROOT',str(tmp_path/'csv'))
    monkeypatch.setenv('GUANMAI_LISTING_CSV',str(tmp_path/'unavailable-roster.csv'))
    monkeypatch.setenv('GUANMAI_IPO_STORE',str(tmp_path/'ipo-dates.json'))
    monkeypatch.setattr(daily,'ROOT',tmp_path/'warehouse')
    codes={'000001','600001','920001'}
    def bar(day,price=10):return dict(t=day,o=price,h=price,l=price,c=price,v=10,a=100)
    dates=['2018-03-01','2024-08-29','2026-12-08','2026-12-09','2026-12-10']
    async def calendar():return dates
    async def directory(lo,hi):return lo,hi,codes
    async def dated(d):return d,codes
    async def candidates(at,prev):return ['920001'],[]
    monkeypatch.setattr(worker,'stored_calendar',calendar);monkeypatch.setattr(worker,'window_directory',directory)
    monkeypatch.setattr(worker,'dated_directory',dated);monkeypatch.setattr(quote_calibrate,'candidates',candidates)
    for code in codes:
        p=qfq_archive.path_for(code);p.parent.mkdir(parents=True)
        p.write_text('日期,股票代码\n'+''.join(d+','+code+'\n' for d in dates[:2]))
    with closing(daily.connect()) as db,db:
        db.executemany('INSERT INTO series VALUES(?,?,?,?,?)',[(c,'f','before','kline_history',json.dumps([bar(dates[1])])) for c in codes])
    class FakeClient:
        sent=[]
        ipo_calls=0
        async def connect(self):pass
        async def close(self):pass
        async def call(self,api,params,**kwargs):
            if api=='basic_ipo_calendar':
                self.ipo_calls+=1
                assert params=={}
                return dict(ok=True,data=[dict(zqdm='600001',sgrq='2018-02-20',ssrq='2018-03-01')],
                            _meta=dict(remoteCalls=1))
            self.sent.append((api,params['full_code'],params['st'],params['cq']))
            code=params['full_code'].split('.')[0]
            data=[bar(d,-4 if code=='600001' and d==dates[0] else 10)
                  for d in dates if d.replace('-','')>=params['st']]
            return dict(ok=True,data=data,_meta=dict(remoteCalls=1))
    gateway=FakeClient()
    monkeypatch.setattr(worker,'liangmai',gateway)
    args=SimpleNamespace(codes=None,start=dates[-2],end=dates[-1],priority_codes='',output=tmp_path/'campaign')
    await worker.run(args)
    first=list(gateway.sent)
    assert gateway.ipo_calls==1
    assert json.loads((args.output/'status.json').read_text())['wire_calls_this_run']==len(first)+1
    assert first[0]==('market_bj_kline','920001.BJ','20180301','f')
    assert sorted(x[1].split('.')[0] for x in first)==['000001','600001','600001','920001']
    with closing(sqlite3.connect(args.output/'progress.sqlite3')) as db:
        assert dict(db.execute("SELECT code,status FROM jobs WHERE dataset='long_qfq_revision'"))=={
            '000001':'complete','600001':'chart_complete','920001':'complete'}
    with closing(daily.connect()) as db:
        assert dict(db.execute("SELECT code,json_extract(payload,'$[0].t') FROM series"))=={
            '000001':dates[0],'600001':dates[1],'920001':dates[0]}
    await worker.run(args)
    assert gateway.sent==first and gateway.ipo_calls==1
    from app.chart_feed import signed_daily
    (chart,_),proof=signed_daily.read('600001')
    assert chart[0]['c']==-4 and chart[-1]['t']==dates[-1] and proof['source_packets']==1
    assert json.loads((args.output/'status.json').read_text())['wire_calls_this_run']==0
