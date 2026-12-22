"""Exercise real async SQL cursors and the cash-account JSON boundary together."""
import json
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from app.database import engine
from app.services import paper_account as account, workbench
from app.services.data_evidence import SH

DAY = '2026-12-14'
PRIOR = ['2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10', '2026-12-11']
CODE = '600001'


def stamp(day, hm):
    return datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SH)


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1', reason='disposable database only')
@pytest.mark.parametrize('has_history', [False, True])
async def test_missing_fourth_volume_commits_account_and_audit(monkeypatch, has_history):
    now = stamp(DAY,'09:51')

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(account, 'datetime', Clock)
    monkeypatch.setenv('GUANMAI_MINUTE_SOURCE', 'snapshot')
    monkeypatch.setattr(workbench, 'evidence', AsyncMock(return_value={
        'basic_trade_calendar': {'payload': PRIOR+[DAY]}}))
    quotes = AsyncMock(return_value={'ok': True, 'data': []})
    monkeypatch.setattr(workbench.liangmai, 'call', quotes)
    bars = [dict(code=CODE, t=f'{DAY} {hm}:00', o=o, c=c, h=c+.01, l=o-.01, v=v,
                 volume_basis='sampled_counter', source='wb_market_minute',
                 quality='ok', execution_local=True, complete=True,
                 observed_at=stamp(DAY,hm).isoformat())
            for hm,o,c,v in [('09:35',10,10.04,100),('09:40',10.04,10.08,100),
                             ('09:45',10.08,10.12,100),('09:50',10.12,10.18,None)]]
    monkeypatch.setattr(account.minute_bars, 'minute_sets', AsyncMock(return_value=({},{})))
    monkeypatch.setattr(account.minute_bars, 'execution_bars5_many', AsyncMock(return_value={CODE:bars}))
    monkeypatch.setattr(account.minute_bars, '_archived_rows', lambda *a: {})
    try:
        await account.initialize(stamp(DAY,'09:00'))
        await account.enable_dynamic(stamp(DAY,'09:00'))
        async with engine.begin() as c:
            await c.execute(text("""INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence,created_at)
                VALUES(:d,:strategy,:code,'测试',CAST(:ev AS JSONB),:created)"""),
                dict(d=DAY, strategy=account.dynamic_entry.STRATEGY, code=CODE, created=stamp(DAY,'09:26'),
                     ev=json.dumps(dict(previous_date=PRIOR[-1],source_frozen_at=PRIOR[-1]+'T17:20:00+08:00',
                                        row=dict(industry='测试'),rank=1))))
            if has_history:
                await c.execute(text("""INSERT INTO wb_market_minute(trade_date,minute,code,open,high,low,price,
                    volume,amount,source_at,batch_id,quality,first_source_at,first_seen_at,observed_at)
                    VALUES(:d,:t,:code,10,11,9,10,:v,:a,:t,'test-tick','ok',:t,:t,:t)"""),
                    [dict(d=stamp(day,'09:44').date(),t=stamp(day,'09:44')+timedelta(minutes=i),
                          code=CODE,v=100+30*i,a=200+300*i) for day in PRIOR for i in range(6)])
        await account.run(now)
        await account.run(now)
        async with engine.connect() as c:
            state = (await c.execute(text('SELECT state FROM wb_sim_account WHERE id=1'))).scalar_one()
            audit = (await c.execute(text('SELECT payload FROM wb_sim_audit WHERE day=:d'),{'d':DAY})).scalar_one()
        assert state['last_tick']==now.isoformat() and not state['orders']
        assert audit['asof']==now.isoformat() and not audit['market']['allowed']
        gate, = state['gates'].values()
        assert gate['volume_evidence']['method']==('prior_sessions_fallback' if has_history else 'unavailable')
        assert 'fallback_days' not in gate['bar']
        assert 'fallback_days' not in audit['decisions'][0]['signal_bar']
        quotes.assert_awaited_once()
    finally:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_market_minute WHERE batch_id='test-tick'"))
            await c.execute(text('DELETE FROM wb_paper_signals WHERE trade_date=:d AND code=:code'),
                            dict(d=DAY,code=CODE))
            await c.execute(text('DELETE FROM wb_sim_audit WHERE day=:d'),{'d':DAY})
            await c.execute(text('DELETE FROM wb_sim_days WHERE day=:d'),{'d':DAY})
            await c.execute(text('DELETE FROM wb_sim_account WHERE id=1'))
