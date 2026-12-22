from datetime import datetime,timedelta
from unittest.mock import AsyncMock
import json
import pytest

from app.services.data_evidence import SH
from app.shadow import store, runner, ledger, holdings

DAYS=['2026-12-11','2026-12-14','2026-12-15','2026-12-16']
CODE='000530'


def at(d,hm):
    return datetime.fromisoformat(DAYS[d]+'T'+hm).replace(tzinfo=SH)


def seed():
    return dict(gate=dict(status='passed',day=DAYS[1]),ledger=ledger.initial(),
                source=dict(day=DAYS[1],finished=True,breadth={}))


@pytest.fixture
def root(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_SHADOW_ROOT',str(tmp_path))
    (tmp_path/'pilot.json').write_text(json.dumps(dict(day=DAYS[1],enabled=True)))
    return tmp_path


def test_private_gate_no_mutating_get_or_duplicate_account(root):
    assert store.summary()['gate']['status']=='waiting'
    assert not (root/'research.sqlite3').exists()
    assert store.save(0,seed())==1
    with pytest.raises(RuntimeError):store.save(0,seed())
    assert store.load()[0]==1
    (root/'research.sqlite3').rename(root/'test-archive')
    with pytest.raises(RuntimeError):store.load()
    with pytest.raises(RuntimeError):store.save(0,seed())


def test_failed_promotion_never_creates_ledger(root):
    doc={}
    runner.promote(doc,dict(day=DAYS[1],**{k:str(root/k) for k in runner.pilot.FILES}),at(1,'11:36'),DAYS)
    assert doc['gate']['status']=='failed' and 'ledger' not in doc
    store.save(0,doc)
    assert not (root/'promoted').exists()
    assert store.summary()['report'] is None


def test_no_closed_day_or_lunch_admission():
    assert not runner.session_due(at(0,'09:42')+timedelta(days=1),{})
    assert not runner.session_due(at(2,'12:00'),{})
    assert not runner.session_due(at(2,'09:15'),{})
    assert runner.session_due(at(2,'09:26'),{})
    assert runner.session_due(at(2,'14:53'),{})
    assert not runner.session_due(at(2,'15:35'),dict(report={'settled':True,'day':DAYS[2]}))


async def test_full_restart_new_candidate_day_buy_hold_exit_close(root,monkeypatch):
    now=at(2,'09:42:10')
    monkeypatch.setattr(runner,'clock',lambda:now)
    day=DAYS[2]
    sig=dict(day=day,id='one',code=CODE,name='测试股',strategy='正式池双验',rank=1,formal=True,
             quote=at(2,'09:42').isoformat(),received=at(2,'09:42:03').isoformat(),
             at=at(2,'09:42:05').isoformat(),price=10.10,lots=1000,
             trigger=dict(signal_at=at(2,'09:41:09').isoformat()),
             limits=dict(t=day,code=CODE,base=10,h=11,l=9,observed_at=at(2,'09:35:15').isoformat()))
    pools=[]
    async def observe(feed,t,days):
        pools.append(t.date().isoformat())
        assert not feed
        feed.update(day=pools[-1],status='完成',frozen_at=t.isoformat(),finished=True,
                    roster={CODE:dict(rank=1,name='测试股',formal=True)} if t==at(2,'09:42:10') else {},
                    signals=[sig,dict(sig,id='watch',formal=False)] if pools[-1]==day else [])
    monkeypatch.setattr(runner.signals,'collect',observe)
    async def quote(s,*_):
        px=9.60
        q=now.replace(hour=15,minute=0,second=0) if now.hour>=15 else now-timedelta(seconds=1)
        return {CODE:dict(quote=dict(code=CODE,t=q.isoformat(),p=px,h=10.2,l=9.50,o=10,yc=10 if now.day==15 else 9.60,pc=-4,v=300),
            received_at=now.isoformat(),limits=[dict(code=CODE,t=q.date().isoformat(),h=10.56,l=8.64,base=9.60)])}
    monkeypatch.setattr(holdings,'packets',quote)
    base=seed()
    assert await runner.step(base,now,DAYS)
    assert base['report']['selected']==CODE and base['report']['positions'][0]['shares']==900
    assert len(base['report']['decisions'])==1
    store.save(0,base)
    for m in [at(2,'10:12'),at(2,'15:01'),at(3,'09:42:10'),at(3,'15:01')]:
        now=m
        rev,doc=store.load()
        assert await runner.step(doc,now,DAYS)
        store.save(rev,doc)
    assert pools==DAYS[2:]
    d1=store.summary(day)['report']
    assert d1['settled'] and len(d1['orders'])==1 and d1['positions']
    assert d1['strategies'][0]['win_rate'] is None
    d2=store.summary()['report']
    assert d2['day']==DAYS[3] and d2['settled'] and not d2['positions'] and not d2['roster']
    assert d2['orders'][0]['side']=='sell' and d2['orders'][0]['reason']=='止损4%'
    assert d2['cash']<10000 and d2['strategies'][0]['closed']==1
    assert d2['strategies'][0]['losses']==1
    assert store.summary(DAYS[0])['report'] is None
    assert store.summary()['dates']==DAYS[2:][::-1]


async def test_calendar_and_missing_close_cannot_invent_trades(root,monkeypatch):
    missing=AsyncMock()
    monkeypatch.setattr(runner.signals,'collect',missing)
    assert not await runner.step(seed(),at(3,'09:42'),DAYS[:-1])
    missing.assert_not_called()
    assert not holdings.usable(dict(code=CODE,t=at(2,'15:00'),p=8.7,v=5),CODE,at(2,'15:00'),at(3,'15:00'),True)
    assert not holdings.usable(dict(code=CODE,t=at(2,'14:59'),p=8.7,v=5),CODE,at(2,'14:59'),at(2,'15:00'),True)
    assert not holdings.usable(dict(code=CODE,t=at(2,'09:40'),p=8.7,v=5),CODE,at(2,'09:39'),at(2,'09:41'),False)


async def test_unapproved_observation_does_not_replay_and_never_writes_account(root,monkeypatch):
    before=dict(gate=dict(day=DAYS[1],status='failed',reason='旧验收缺证'))
    store.save(0,before)
    account_bytes=(root/'research.sqlite3').read_bytes()
    monkeypatch.setattr(runner.signals,'collect',AsyncMock(side_effect=AssertionError('不能补算竞价')))
    for t in [at(2,'09:25'),at(3,'09:26'),at(2,'14:12')]:
        monkeypatch.setattr(runner,'clock',lambda:t)
        await runner.screen_day(t,DAYS[:-1])
    missed=store.summary(DAYS[2])
    assert missed['report'] is None and missed['gate']==before['gate']
    assert missed['screening']['observation_only'] and not missed['screening']['preferred']
    assert '不补选' in missed['screening']['summary']
    assert 'screening' not in store.summary(DAYS[3])
    assert (root/'research.sqlite3').read_bytes()==account_bytes
    assert not (root/'promoted').exists()


async def test_unapproved_runner_switches_to_daily_ranking_restarts_and_rejects_late(root,monkeypatch):
    from app.shadow import signals
    cfg=store.configuration()
    before=dict(gate=dict(day=DAYS[1],status='failed',reason='旧验收缺证'))
    store.save(0,before)
    now=at(2,'09:26:04')
    monkeypatch.setattr(runner,'clock',lambda:now)
    monkeypatch.setattr(runner,'stored_calendar',AsyncMock(return_value=DAYS))
    monkeypatch.setattr(runner,'promote',lambda *_:pytest.fail('过期试验日不应再验收'))
    calls=[]
    async def observe(feed,t,days,*,observation_only):
        assert observation_only is True
        day=t.date().isoformat()
        calls.append(day)
        if t.hour==9 and t.minute==26:
            assert not feed.get('frozen_at') and not feed['roster']
            feed.update(frozen_at=t.isoformat(),status='观察中')
            for rank, code in enumerate(('000530','000531'),1):
                feed['roster'][code]=dict(code=code,name='演示股',rank=rank,formal=True)
                feed['tracks'][code]={signals.DUAL:{}}
        else:
            assert feed['frozen_at'] and len(feed['roster'])==2
            for rank,code in enumerate(('000531','000530'),1):
                feed['signals'].append(dict(
                    id=day+':'+code,day=day,code=code,formal=True,name='演示股',
                    rank=3-rank,strategy=signals.DUAL,quote=at(2,'09:42').isoformat(),
                    received=at(2,'09:42:03').isoformat(),at=at(2,'09:42:05').isoformat(),
                    trigger=dict(signal_at=at(2,'09:41:09').isoformat()),price=10.10,
                    lots=1000,reason='双验通过',limits=dict(t=day,code=code,base=10,h=11,l=9,
                    observed_at=at(2,'09:35:15').isoformat())))
    monkeypatch.setattr(runner.signals,'collect',observe)
    class OneTick(Exception):
        pass
    async def once(delay):
        assert delay<=5
        raise OneTick
    monkeypatch.setattr(runner.asyncio,'sleep',once)
    with pytest.raises(OneTick):
        await runner.run(cfg)
    assert calls==[DAYS[2]]
    soon=store.summary(DAYS[2])['screening']
    assert len(soon['roster'])==2 and soon['preferred'] is None
    now=at(2,'09:42:10')
    with pytest.raises(OneTick):
        await runner.run(cfg)
    picked=store.summary(DAYS[2])['screening']
    assert picked['preferred']['code']=='000530' and len(picked['validation'])==2
    assert not any(k in picked for k in ('cash','positions','orders','ledger'))
    feed=store.load_screen(DAYS[2])['feed']
    feed.pop('preferred')
    feed['screened']={}
    runner._observe_signals(feed,at(2,'09:43'))
    assert not feed.get('preferred')
    assert all('迟到' in issue for issue in feed['screened'].values())
    now=at(3,'09:26:02')
    with pytest.raises(OneTick):
        await runner.run(cfg)
    assert not store.summary(DAYS[3])['screening']['preferred']
    assert store.summary(DAYS[2])['screening']==picked
    assert store.load()==(1,before)


async def test_observation_calendar_timeout_cache_restart_and_holiday(root,monkeypatch):
    now=at(2,'09:26:09')
    monkeypatch.setattr(runner,'stored_calendar',AsyncMock(side_effect=TimeoutError))
    receipt=AsyncMock(return_value=DAYS)
    monkeypatch.setattr(runner,'session_calendar',receipt)
    assert await runner._screen_calendar(now,DAYS)==DAYS
    receipt.assert_not_awaited()
    assert await runner._screen_calendar(now,[])==DAYS
    receipt.assert_awaited_once_with(None,now)
    holiday=DAYS[:2]+DAYS[3:]
    monkeypatch.setattr(runner,'stored_calendar',AsyncMock(return_value=holiday))
    assert await runner._screen_calendar(now,DAYS)==holiday
    assert receipt.await_count==1
    monkeypatch.setattr(runner,'stored_calendar',AsyncMock(return_value=None))
    receipt.return_value=[]
    assert not await runner._screen_calendar(now,[])
    assert not (root/'research.sqlite3').exists()


async def test_daily_runner_recovers_unknown_calendar_before_freeze_and_respects_cutoff(root,monkeypatch):
    cfg=store.configuration()
    before=dict(gate=dict(day=DAYS[1],status='failed',reason='旧验收缺证'))
    store.save(0,before)
    now=at(2,'09:26:09')
    monkeypatch.setattr(runner,'clock',lambda:now)
    monkeypatch.setattr(runner.signals.feed,'clock',lambda:now)
    monkeypatch.setattr(runner,'stored_calendar',AsyncMock(return_value=[]))
    monkeypatch.setattr(runner,'session_calendar',AsyncMock(side_effect=[[],DAYS,DAYS]))
    ticks=iter(range(0,300,10))
    monkeypatch.setattr(runner,'time',type('Time',(),dict(monotonic=lambda:next(ticks))))
    book=AsyncMock(return_value=dict(roster={}))
    monkeypatch.setattr(runner.signals.feed_pool,'read',book)
    class Done(BaseException):
        pass
    delays=[]
    async def advance(delay):
        nonlocal now
        delays.append(delay)
        if len(delays)==1:
            assert not store.load_screen(DAYS[2])
            now+=timedelta(seconds=delay)
        elif len(delays)==2:
            assert store.load_screen(DAYS[2])['feed']['frozen_at']==now.isoformat()
            now=at(3,'09:30:00')
        else:
            raise Done
    monkeypatch.setattr(runner.asyncio,'sleep',advance)
    with pytest.raises(Done):
        await runner.run(cfg)
    assert delays==[5,5,60]
    assert book.await_count==1
    assert '不补选' in store.summary(DAYS[3])['screening']['summary']
    assert store.load()==(1,before)
