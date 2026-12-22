from app.shadow import leader_receipts as lr
from app.shadow.feed_rules import cut

CODE='600001'
A,B='2026-06-16','2026-06-17'
identity=dict(name='合成样本',eligible=True,price=10,anchor_day='2026-06-15',height=1)


def receipt(day,pc,o,c):
    return dict(id=2,fetched_at=cut(day,340),api='paper_daily:test:'+CODE,
                payload=[dict(t=day,pc=pc,o=o,c=c,h=max(o,c),l=min(o,c),v=1000,sf=0)])


def test_delayed_first_only_and_price_continuity():
    bars={(A,CODE):[receipt(A,10,10,10.4)],(B,CODE):[receipt(B,10.4,10.6,10.1)]}
    assert lr.first_bearish(CODE,identity,[A,B],bars)['price']==10.1
    assert not lr.first_bearish(CODE,dict(identity,eligible=False),[A,B],bars)
    assert not lr.first_bearish(CODE,identity,[A],bars)
    for values in [[],[receipt(A,10,10.6,10.4)],[receipt(A,10,10,10.5)],
                   [dict(receipt(A,10,10,10.4),fetched_at=cut(B,340))]]:
        assert not lr.first_bearish(CODE,identity,[A,B],{**bars,(A,CODE):values})


def test_full_intraday_sequence_and_no_future():
    bars=[dict(t=cut(A,i),o=10,c=9.8,l=9.5,h=10,pc=10,sf=0,v=100) for i in
          (*range(5,121,5),*range(215,331,5))]
    r=dict(id=5,api='intraday_5:'+CODE,fetched_at=cut(A,365),payload=bars)
    assert lr.candle(A,CODE,r)['price']==9.8
    assert not lr.candle(A,CODE,dict(r,fetched_at=cut(B,365)))
    assert not lr.candle(A,CODE,dict(r,payload=bars[:-1]))
    assert not lr.candle(A,'600002',r)
    assert not lr.candle(A,CODE,dict(r,payload=[dict(x,cq='f') for x in bars]))


def test_prior_high_without_industry_followers_explained():
    high=dict(mc='例',dm=CODE,hy='行业',fbt='145400',lbc=5)
    assert '无其他涨停' in lr._why_not(high,[high])
    assert '未在行业' in lr._why_not(high,[high,dict(high,dm='600002',fbt='095500')])
