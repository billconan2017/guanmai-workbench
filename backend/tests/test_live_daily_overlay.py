from datetime import datetime, timedelta

import pytest
from app.services import viewed_quote as view
from app.services.history_catalog import chart_cutoff

NOW = datetime(2026,12,11,12,30,tzinfo=view.SH)
TODAY = '2026-12-11'
PREVIOUS = '2026-12-10'
CODE = '600519'
ROW = dict(dm=CODE,t=TODAY+' 11:28:31',o=1538.68,h=1538.68,l=1510.60,p=1533.8,yc=1525.52,pv=2117584,cje=3228174300)

def receipt(rows):
    return view.full_market_chart_quote(rows,NOW-timedelta(minutes=58),CODE,PREVIOUS,NOW)

def test_whole_market_ohlc_is_from_one_real_session_and_keeps_source_time():
    q=receipt([ROW])
    assert (q['open'],q['high'],q['low'],q['price'])==(1538.68,1538.68,1510.60,1533.8)
    assert q['quote_at']=='2026-12-11T11:28:31+08:00' and q['state']=='archived'
    assert q['volume_shares']==2117584
    for patch in ({'dm':'000001'},{'t':'2026-12-10 14:50:00'},{'t':TODAY+' 12:29:00'},{'l':1550}):
        assert receipt([{**ROW,**patch}]) is None
    assert receipt([ROW,{**ROW,'o':1520}]) is None
    assert receipt([ROW,{**ROW,'o':1520},{**ROW,'t':TODAY+' 11:29:00'}])
    assert receipt([{**ROW,'pv':35}])['volume_shares'] is None

@pytest.mark.asyncio
async def test_midday_daily_keeps_completed_qfq_data_and_requires_price_basis(monkeypatch):
    async def calendar(day):return 'open',PREVIOUS
    async def archived(code,day,previous,now):return receipt([ROW])
    monkeypatch.setattr(view,'trading_day',calendar)
    monkeypatch.setattr(view,'archived_snapshot',archived)
    history={'items':[{'t':PREVIOUS,'c':ROW['yc']}]}
    result=await view.daily_forming(history,CODE,'2026-12-08','latest',NOW)
    forming=result['forming']
    assert len(result['items'])==1 and 'forming' not in history
    assert forming['t']==TODAY and forming['c']==ROW['p'] and forming['complete'] is False
    assert forming['session']=='break' and forming['asof']==TODAY+'T11:28:31+08:00'
    for mode,day in [('signal',TODAY),('asof','2026-12-08')]:
        assert (await view.daily_forming(history,CODE,day,mode,NOW))['forming'] is None
    for last in ({'t':TODAY,'c':1},{'t':PREVIOUS,'c':1518},{'t':'2026-12-09','c':ROW['yc']}):
        assert not (await view.daily_forming({'items':[last]},CODE,TODAY,'asof',NOW))['forming']
    raw=await view.daily_forming({'items':[]},CODE,TODAY,'latest',NOW)
    assert raw['forming']['adjustment']=='n'

def test_history_date_mode_uses_the_close_but_keeps_signal_strict_and_live_unsettled():
    assert chart_cutoff('2026-12-08','asof',NOW)=='2026-12-09'
    assert chart_cutoff('2026-12-08','signal',NOW)=='2026-12-08'
    assert chart_cutoff(TODAY,'asof',NOW)==TODAY
    assert chart_cutoff(TODAY,'asof',NOW.replace(hour=16))=='2026-12-12'


def test_clicking_incomplete_stocks_prioritizes_one_shared_worker_without_starving_others(tmp_path,monkeypatch):
    from app.services import chart_history_priority as priority
    monkeypatch.setattr(priority.daily_warehouse,'ROOT',tmp_path)
    for code in ('000009','000008','000007','000006','000005','000009'):
        priority.request(code,TODAY)
    remaining=dict.fromkeys(f'{i:06d}' for i in range(1,10))
    picked=priority.next_batch(remaining,TODAY)
    assert len(picked)==5 and '000001' in picked and '000009' in picked
    assert len(remaining)==4 and set(picked).isdisjoint(remaining)
    assert len(priority.requested(TODAY))==5 and not priority.requested(PREVIOUS)
