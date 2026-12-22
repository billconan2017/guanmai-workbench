from datetime import datetime
from zoneinfo import ZoneInfo
from app.services.autocollect import slots

def at(s):return datetime.fromisoformat(s).replace(tzinfo=ZoneInfo('Asia/Shanghai'))

def test_no_lunch_weekend_or_late_auction():
    assert slots(at('2026-09-19T09:26:00'))==[]
    assert slots(at('2026-09-17T12:00:00'))==[]
    assert slots(at('2026-09-17T09:24:00'))==[]
    assert slots(at('2026-09-17T09:26:00'))==[('09:26','pre'),('09:26','paper')]
    assert all(stage!='pre' for _,stage in slots(at('2026-09-17T09:31:00')))

def test_coalesce_intervals_and_latest_close_slot():
    assert slots(at('2026-09-17T09:34:59'))==[('09:30','live'),('09:30','intraday'),('09:34','watchquote')]
    assert slots(at('2026-09-17T15:20:00'))==[]
    assert slots(at('2026-09-17T19:00:00'))==[('17:30',s) for s in ('review','paper','intraday','history')]
    assert slots(at('2026-09-17T23:59:00'))==[('22:00',s) for s in ('review','paper','intraday','history')]

def test_intraday_uses_same_bucket_after_native_publication_delay():
    before=slots(at('2026-12-10T10:21:29'))
    assert ('10:20','intraday') not in before
    assert ('10:20','live') in before and ('10:21','watchquote') in before
    assert ('10:20','intraday') in slots(at('2026-12-10T10:21:30'))
    assert ('10:20','intraday') in slots(at('2026-12-10T10:24:59'))
    assert ('11:30','intraday') in slots(at('2026-12-10T11:30:00'))

import os
import pytest
from sqlalchemy import text
from app.services import autocollect as ac
from app.database import engine

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='disposable database only')
async def test_calendar_gate_and_durable_duplicate_prevention(monkeypatch):
    async def ev(day):return {'basic_trade_calendar':{'status':'ready','payload':['2026-09-18']}}
    monkeypatch.setattr(ac.wb,'evidence',ev)
    calls=[]
    async def start(day,stage,codes):
        calls.append(stage)
        async with engine.begin() as c:
            await c.execute(text("INSERT INTO wb_jobs(id,status,stage,trade_date,total) VALUES('timer-test','done',:s,:d,0)"),{'s':stage,'d':day})
        async with engine.begin() as c:
            await c.execute(text("UPDATE wb_jobs SET results=CAST(:r AS JSONB) WHERE id='timer-test'"),{'r':'[{"api":"auction_morning_grab_amount","status":"ready"}]'})
        return {'ok':True,'job_id':'timer-test'}
    monkeypatch.setattr(ac.wb,'start_job',start)
    monkeypatch.setattr(ac,'slots',lambda now:[('09:26','pre')])
    # The auction poller shares this tick; keep the calendar-gate test isolated
    # from its background day task (covered by test_auction_poll.py).
    from app.services import auction_poll
    monkeypatch.setattr(auction_poll,'trigger',lambda now=None:None)
    try:
        assert (await ac.tick(at('2026-09-17T09:26:00')))['state']=='closed'
        assert not calls
        assert (await ac.tick(at('2026-09-18T09:26:00')))['state']=='started'
        assert (await ac.tick(at('2026-09-18T09:27:00')))['state']=='already_run'
        assert calls==['pre']
    finally:
        await engine.dispose()

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='disposable database only')
async def test_evidence_history_preserves_previous_snapshot():
    try:
        await ac.wb.save_evidence('archive-test','2026-09-01',{'ok':True,'data':[{'p':10}]})
        await ac.wb.save_evidence('archive-test','2026-09-01',{'ok':True,'data':[{'p':11}]})
        async with engine.connect() as c:
            rows=(await c.execute(text("SELECT payload FROM wb_evidence_history WHERE api='archive-test' ORDER BY id"))).scalars().all()
            assert [r[0]['p'] for r in rows]==[10,11]
        assert (await ac.wb.evidence('2026-09-01'))['archive-test']['payload'][0]['p']==11
    finally:
        await engine.dispose()


def test_retry_incomplete_auction_and_freeze_but_not_valid_empty_selection():
    from app.services.autocollect import retry_needed
    assert retry_needed('pre','done',[{'api':'auction_morning_grab_amount','status':'empty'}])
    assert retry_needed('pre','done',[{'api':'auction_morning_grab_amount','status':'error'}])
    assert not retry_needed('pre','done',[{'api':'auction_morning_grab_amount','status':'ready'}])
    assert retry_needed('paper','done',[{'freeze':{'state':'auction_evidence_incomplete'}}])
    assert not retry_needed('paper','done',[{'freeze':{'state':'frozen','count':0}}])
    assert not retry_needed('pre','running',[])


def test_watch_rotation_keeps_selected_and_covers_observation_pool():
    from app.services.autocollect import rotating_watch_codes
    selected=['000001','000002'];pool=[f'{i:06d}' for i in range(1,33)]
    a=rotating_watch_codes(selected,pool,0);b=rotating_watch_codes(selected,pool,1)
    assert a[:2]==b[:2]==selected
    assert len(a)==len(b)==20 and len(set(a))==20
    assert set(a+b)==set(pool)


def test_intraday_codes_keep_open_and_same_day_closed_positions_under_budget():
    from app.services.autocollect import intraday_codes
    day='2026-12-09'
    account={'positions':[{'code':'600198'},{'code':'000158','closed_at':day}],
             'orders':[{'code':'000158','at':day+'T09:31:00'},{'code':'000530','at':'2026-12-04T09:34:00'}]}
    assert intraday_codes(account,day,['000001','600198','000002'],['000003'],limit=4)==[
        '600198','000158','000001','000002']

def test_two_existing_native_pulls_cover_28_candidates_including_the_tail():
    from app.services.autocollect import intraday_codes
    selected=[f'{i:06d}' for i in range(1,29)]
    account={'positions':[{'code':'600198'}]}
    rounds=[intraday_codes(account,'2026-12-10',selected,[],rotation=i) for i in (126,127)]
    assert all(len(r)==20 and r[0]=='600198' for r in rounds)
    assert set(selected)<=set(rounds[0]+rounds[1])
