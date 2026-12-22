"""Synthetic native receipts only. No production database, files or gateway."""
import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.shadow import feed_pool, feed_sources as source, signals as sg
from app.shadow.feed_rules import cut, DUAL, PULL, LEADER
from app.services.recent_replay import choose_candidates

DAY='2026-06-18'
DAYS=['2026-06-16','2026-06-17',DAY]
CODE='000001'
PREV=DAYS[-2]


def stamp(i,seconds=18,d=DAY):
    return cut(d,i)+timedelta(seconds=seconds)


def row(i,p=1010,op=None):
    op=p if op is None else op
    return dict(t=cut(DAY,i).isoformat(),o=op/100,c=p/100,h=max(p,op)/100,
                l=min(p,op)/100,v=5000,a=5000*p,sf=0,pc=10)


def fixture(leader=False,formal=True):
    a=dict(code=CODE,name='模拟股',rank=1,formal=formal,score=87,base=10,
           auction_id=21,auction_pct=1,auction_at=stamp(-4,3).isoformat(),
           board={'code':CODE,'signal_day':PREV,'identity':{'eligible':True,'kind':'首板启动龙',
           'industry':'示例行业','anchor_day':DAYS[0],'followers':2,'follower_codes':['600002','600003']}} if leader else None)
    return dict(roster={CODE:a},official_count=int(formal))


def market(t,at,n=5000,up=3000):
    return dict(asof=t.isoformat(),ok=n>=4500,batch='market',n=n,up=up,pct=up*100/n,
        first=(t-timedelta(seconds=42)).isoformat(),last=(t-timedelta(seconds=38)).isoformat(),
        observed=(t+timedelta(seconds=10)).isoformat())


class Harness:
    def __init__(self,mp,book):
        self.book=book
        self.at=stamp(-4)
        self.state={}
        self.calls=0
        self.gaps=set()
        self.missing=set()
        self.prices={i:1010 if i==0 else 1020 if i<=5 else 1040 for i in range(120)}
        self.up=3000
        self.count=5000
        mp.setattr(source,'clock',lambda:self.at)
        mp.setattr(source,'local',self.local)
        mp.setattr(source,'breadth',self.broad)
        mp.setattr(source,'peer_changes',self.peers)
        mp.setattr(feed_pool,'read',self.freeze)
        mp.setattr(source,'backstop',self.remote)

    async def peers(self,t,batch,codes):
        return {k:1. for k in codes}

    async def broad(self,t,at):
        return market(t,at,self.count,self.up)

    async def freeze(self,*args):
        return self.book

    async def remote(self,*args):
        self.calls+=1
        return {},'429'

    async def local(self,day,codes,end,at):
        n=(end-cut(DAY,0))//timedelta(minutes=1)
        rows=[row(i,self.prices[i],self.prices[i-1] if i else None) for i in range(n+1)
              if i not in self.gaps]
        return {k:source.parse(k,day,rows,at,end,'mock') for k in codes}

    async def tick(self,i,sec=18,remote=False):
        self.at=stamp(i,sec)
        await sg.collect(self.state,self.at,DAYS,allow_remote=remote)
        self.state=json.loads(json.dumps(self.state))
        return self.state

    async def play(self,*minutes):
        for i in minutes:
            await self.tick(i)
        return self.state


async def test_single_feed_two_detectors_freshness_and_restart(monkeypatch):
    h=Harness(monkeypatch,fixture())
    h.prices.update({15:1030,20:1050,21:1050})
    state=await h.play(-4,5,10,11,12,12,20,21,21)
    assert [(x['strategy'],x['quote'][11:16]) for x in state['signals']]==[(DUAL,'09:42'),(PULL,'09:51')]
    assert len(set(x['id'] for x in state['signals']))==2
    assert state['breadth']['09:40']['up']==3000
    for x in state['signals']:
        assert x['trigger']['signal_at']<x['quote']<=x['received']<=x['at']
        assert x['lots']==5000 and x['limits']['l']==9 and x['limits']['h']==11
        assert x['limits']['observed_at']<=x['at']
    assert h.calls==0 and not state.get('orders')


async def test_reconfirm_only_after_deviation(monkeypatch):
    h=Harness(monkeypatch,fixture())
    h.prices.update({11:1060,15:1042,16:1043,17:1043})
    state=await h.play(-4,5,10,11,15,16,17)
    sig,=state['signals']
    assert sig['quote'][11:16]=='09:47' and sig['trigger']['anchors']==[10.4,10.42]


@pytest.mark.parametrize('formal',[False,True])
async def test_leader_observer_routing(monkeypatch,formal):
    h=Harness(monkeypatch,fixture(leader=True,formal=formal))
    state=await h.play(-4,5,10,11,12,15,16)
    target=state['signals'] if formal else state['observations']
    assert [(x['code'],x['quote'][11:16]) for x in target if x['strategy']==LEADER]==[(CODE,'09:46')]
    if not formal:
        assert state['signals']==[]


@pytest.mark.parametrize('count,up',[(5000,2500),(4499,3000)])
async def test_breadth_fails_closed(monkeypatch,count,up):
    h=Harness(monkeypatch,fixture())
    h.count,h.up=count,up
    state=await h.play(-4,5,10,11,12)
    assert not state['signals'] and 'want' not in state['tracks'][CODE][DUAL]


def packet(n, t, received, api='market_snapshot_youzi'):
    rows=[dict(dm=f'{600000+i:06d}', t=t.isoformat(), src='youzi', p=10.1, yc=10,
               pc=1, v=1000, amt=1010000) for i in range(n)]
    return dict(id=85, api=api, fetched_at=received, packet=json.dumps(rows))


def test_raw_single_cut_requires_4500_distinct_timely_observed_prices():
    t,source_at,received,at=cut(DAY,10),stamp(9),stamp(10,5),stamp(10,10)
    receipt=packet(4500,source_at,received)
    def evaluate(r, verified=()):
        return source._receipt_slice(t,at,r,verified,{'600001','688888'})
    result=evaluate(receipt)
    assert result['n']==result['up']==4500 and result['peer_changes']=={'600001':1.0}
    assert result['batch']=='receipt:85' and result['observed']==received.isoformat()
    assert not evaluate(dict(receipt,fetched_at=at+timedelta(seconds=1)))
    assert not evaluate(dict(receipt,fetched_at=source_at-timedelta(seconds=1)))
    rows=json.loads(receipt['packet'])
    last=rows.pop()
    # Duplicates, out-of-window, later revisions and missing clocks cannot
    # supply a 4500th code. No substitution of receipt time.
    excluded=[rows[0],dict(last,t=cut(DAY,9).isoformat()),dict(last,t=received.isoformat()),
              dict(last,t=None),dict(last,v=0)]
    assert not evaluate(dict(receipt,packet=json.dumps(rows+excluded)))
    lm=dict(receipt,api='market_snapshot_all')
    verified={(r['dm'],source_at) for r in rows}
    assert not evaluate(lm,verified)
    verified.add((last['dm'],source_at))
    assert evaluate(lm,verified)['n']==4500


async def test_observation_reads_one_intact_packet_never_blends_or_relabels_peers(monkeypatch):
    h=Harness(monkeypatch,fixture(leader=True))
    await h.play(-4,5,10)
    h.at=stamp(15,12)
    h.count=4499
    rows=MagicMock()
    rows.mappings.return_value.all.return_value=[
        packet(3000,stamp(14),stamp(15,10)),packet(4500,stamp(14),stamp(15,5))]
    conn=MagicMock()
    conn.__aenter__.return_value.execute=AsyncMock(return_value=rows)
    engine=MagicMock()
    engine.connect.return_value=conn
    monkeypatch.setattr(source,'engine',engine)
    monkeypatch.setattr(source,'peer_changes',AsyncMock(side_effect=AssertionError('混入其他截面')))
    await sg._breadth(h.state,cut(DAY,15),h.at)
    assert not h.state['breadth']['09:45']['ok']
    engine.connect.assert_not_called()
    await sg.collect(h.state,h.at,DAYS,allow_remote=False,observation_only=True)
    b=h.state['breadth']['09:45']
    assert b['n']==4500 and b['observed']==stamp(15,5).isoformat()
    assert h.state['changes']=={'600002':1.0,'600003':1.0}
    assert 'peer_changes' not in b
    assert h.state['tracks'][CODE][LEADER]['want']==16
    engine.connect.assert_called_once()


async def test_observation_skips_raw_receipts_when_projected_packet_is_complete(monkeypatch):
    h=Harness(monkeypatch,fixture())
    await h.play(-4)
    h.at=stamp(10)
    probe=AsyncMock(side_effect=AssertionError('已有完整截面'))
    monkeypatch.setattr(source,'observation_breadth',probe)
    await sg._breadth(h.state,cut(DAY,10),h.at,observation_only=True)
    probe.assert_not_awaited()


async def test_no_retroactive_or_ambiguous_evidence(monkeypatch):
    h=Harness(monkeypatch,fixture())
    await h.play(-4,5,10,11)
    await h.tick(12,56)
    assert not h.state['signals']
    assert h.state['tracks'][CODE][DUAL]['status']=='缺证'
    h=Harness(monkeypatch,fixture())
    await h.play(-4,5)
    h.prices[5]+=1
    await h.play(10,11,12)
    assert not h.state['signals']
    assert all(v['status']=='缺证' for v in h.state['tracks'][CODE].values())


async def test_gateway_cooldown_no_new_requests(monkeypatch):
    h=Harness(monkeypatch,fixture())
    await h.tick(-4)
    h.gaps.add(5)
    for sec in (9,15,31,42,56):
        await h.tick(5,sec,remote=True)
    assert h.calls==1
    assert h.state['tracks'][CODE][DUAL]['status']=='缺证'


async def test_calendar_and_missing_roster_preserve_market_sample(monkeypatch):
    h=Harness(monkeypatch,fixture())
    # Holiday even though it is a weekday.
    assert await sg.collect({},h.at,DAYS[:-1])=={}
    state=await h.play(0,5,10,11)
    assert state['status'].startswith('盘前未取得') and not state['signals']
    assert state['breadth']['09:40']['ok']
    h.at=stamp(-4,d='2026-06-22')
    await sg.collect(state,h.at,[*DAYS,'2026-06-22'],allow_remote=False)
    assert state['day']=='2026-06-22' and not state['breadth']


def test_ordinary_price_day_and_volume_guards():
    opening=row(0)
    assert source.opening_limits(CODE,'示例',DAY,opening,stamp(1))['base']==10
    for bad in [dict(pc=None),dict(dm='000001.SH'),dict(v=500000),dict(cq='q'),dict(sf=1)]:
        with pytest.raises(ValueError):
            source.opening_limits(CODE,'示例',DAY,{**opening,**bad},stamp(1))
    with pytest.raises(ValueError):
        source.opening_limits(CODE,'*ST示例',DAY,opening,stamp(1))
    assert not source.parse(CODE,DAY,[row(5)],stamp(4),cut(DAY,5),'mock')


def test_official_verification_compares_real_batch_receipts():
    raw=[dict(code=CODE,time=DAY,name='模拟股',qczf=3,qccje=50e6,qcwtje=1e8)]
    rows=choose_candidates(raw,DAY,{CODE})
    signal=dict(row=rows[0],strategy='close_auction_v2',origin='prospective',
                previous_date=PREV,auction_fetched_at=stamp(-4,2).isoformat())
    frozen=dict(created_at=stamp(480,d=PREV),payload=dict(rows=[dict(code=CODE,name='模拟股',price=10)]))
    batch=dict(created_at=stamp(-4,3),payload=dict(primary='close_auction_v2',previous_date=PREV,
            signals=[signal],auction_decisions=[dict(code=CODE,selected=True)]))
    selected={CODE:dict(id=123,created_at=batch['created_at'],row=rows[0])}
    au=dict(created_at=stamp(-4,2),id=234,payload=raw)
    assert feed_pool.verify(DAY,PREV,frozen,batch,selected,au,{})['roster'][CODE]['rank']==1
    raw[0]['qczf']=2
    with pytest.raises(ValueError):
        feed_pool.verify(DAY,PREV,frozen,batch,selected,au,{})


async def test_wire_order_cannot_promote_an_earlier_arriving_lower_rank(monkeypatch):
    book=fixture()
    k2='600003'
    book['roster'][k2]=dict(book['roster'][CODE],code=k2,rank=2)
    h=Harness(monkeypatch,book)
    await h.play(-4,5,10,11)
    async def local(day,codes,end,at):
        result=await h.local(day,codes,end,at)
        if at.second<30:
            result[CODE].pop(12)
        return result
    monkeypatch.setattr(source,'local',local)
    await h.tick(12,15)
    assert h.state['signals']==[]
    await h.tick(12,32)
    assert [s['rank'] for s in h.state['signals']]==[1,2]


async def test_unverified_height_and_no_followers_never_qualify(monkeypatch):
    book=fixture(leader=True,formal=False)
    book['roster'][CODE]['board']={'pre_streak':4}
    h=Harness(monkeypatch,book)
    state=await h.play(-4,5,10,15,16)
    assert not state['signals'] and not state['observations'] and not state['tracks'][CODE]


@pytest.mark.parametrize("missing", [True,False])
async def test_fading_or_missing_peers_block_leader_only(monkeypatch,missing):
    h=Harness(monkeypatch,fixture(leader=True))
    async def weak(t,batch,codes):
        return {} if missing else {k:-.1 for k in codes}
    monkeypatch.setattr(source,'peer_changes',weak)
    s=await h.play(-4,5,10,11,12,15,16)
    assert [x['strategy'] for x in s['signals']]==[DUAL]
    assert s['tracks'][CODE][LEADER]['status']==('缺证' if missing else '结束')


async def test_pilot_leader_preview_never_enters_book(monkeypatch):
    from app.shadow import runner
    h=Harness(monkeypatch,fixture(leader=True))
    docs={}
    for i in (-4,5,10,15,16):
        h.at=stamp(i)
        await runner.preview(docs,dict(day=DAY),h.at,DAYS)
    assert docs['preview']['roster'][0]['formal'] is False
    assert docs['preview']['assessments'][0]['state']=='仅观察'
    assert docs['gate']['status']=='waiting' and not docs['pilot_feed']['signals']
    assert 'ledger' not in docs and 'report' not in docs


@pytest.mark.parametrize('pullback',[True,False])
async def test_read_only_screen_runs_real_detectors_and_freezes_first_pick(tmp_path,monkeypatch,pullback):
    from app.shadow import runner,store
    monkeypatch.setenv('GUANMAI_SHADOW_ROOT',str(tmp_path))
    (tmp_path/'pilot.json').write_text(json.dumps(dict(enabled=True,day=PREV)))
    h=Harness(monkeypatch,fixture(leader=True))
    if pullback:
        h.prices.update({15:1030,20:1050,21:1050})
    monkeypatch.setattr(runner,'clock',lambda:h.at)
    for i in (-4,5,10,11,12,15,16,20,21):
        h.at=stamp(i)
        await runner.screen_day(h.at,DAYS)
    report=store.summary(DAY)
    view=report['screening']
    assert [r['checked'] for r in view['strategies']]==[1,1,1]
    assert [r['triggered'] for r in view['strategies']]==([1,1,0] if pullback else [1,0,1])
    assert view['preferred']['code']==CODE and view['preferred']['strategy']==DUAL
    assert view['preferred']['screened_at']==stamp(12).isoformat()
    assert not report['report'] and not (tmp_path/'research.sqlite3').exists()
    assert h.calls==0
