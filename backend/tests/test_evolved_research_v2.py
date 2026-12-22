from app.services.evolved_research_v2 import evaluate,select

def f():return dict(gate='confirmed',gap=1,body_pct=1,chase=-.1,close_location=.8,market_ratio=1.1,sector_count=4,sector_delta=1,trend_ok=True,bias=10,theme='科技',positive_lhb=True)

def test_remove_trend_removes_gate_and_score_not_just_label():
 a=f();b={**a,'trend_ok':False,'bias':None}
 assert not evaluate(b,'v1')['eligible']
 assert evaluate(b,'soft_trend')['eligible']
 assert evaluate(a,'soft_trend')['score']==evaluate(b,'soft_trend')['score']

def test_no_chase_is_asymmetric_and_does_not_replace_losers():
 a=f();assert evaluate(a,'combined')['eligible']
 assert not evaluate({**a,'chase':.01},'combined')['eligible']
 assert not evaluate({**a,'chase':-1.1},'combined')['eligible']
 rows=[{'day':'2025-01-02','code':'000001','features':a,'future':-10}]
 result=select(rows,'combined',['2025-01-02'])
 rows[0]['future']=10
 assert result[0]['code']==select(rows,'combined',['2025-01-02'])[0]['code']
