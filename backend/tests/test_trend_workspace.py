from datetime import date,timedelta
from app.services.trend_workspace import structure,price_paths
from app.services import trend_workspace as tw

def sample():
 days=[(date(2025,1,1)+timedelta(days=i)).isoformat() for i in range(80)]
 bars=[dict(t=d,o=10+i*.02,h=10.01+i*.02,l=9.99+i*.02,c=10+i*.02,a=2e8) for i,d in enumerate(days)]
 return days,bars

def test_trend_cutoff_and_missing():
 days,bars=sample()
 result=structure(bars,days[70],days)
 assert result['state']=='candidate'
 assert result['signal_date']==days[69]
 assert result==structure(bars[:70],days[70],days)
 assert structure(bars[:69],days[70],days)['state']=='missing'

def test_trend_gates():
 days,bars=sample()
 for b in bars:b['a']=1
 assert structure(bars,days[70],days)['state']=='excluded'
 bars[69]['l']=100
 assert structure(bars,days[70],days)['state']=='invalid'

def test_price_paths_no_future(monkeypatch):
 days,bars=sample()
 monkeypatch.setattr(tw.dw,'read_series',lambda code,day:{'items':bars})
 paths=price_paths('000001',days[60],days[63],days)['items']
 assert paths[0]['change_pct'] is not None
 assert paths[1]['change_pct'] is not None
 assert paths[2]['change_pct'] is None
 assert paths[3]['change_pct'] is None
