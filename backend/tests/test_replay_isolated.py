"""Read-only replay acceptance inside the disposable cluster.

Seeds the real-shaped morning (one fully sampled qualified breakout, one
no-data candidate, prior-session volume rows for the identical-basis fallback)
and runs scripts/replay_dynamic_20261211.py against it. Asserts terminal
absorption (no flips after expiry), PIT gap minutes, the 11:30 close
absorption (11:25 is refresh only) and that the replay never writes account
state or creates fills.
"""
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH

DAY = '2026-12-11'
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))


def at(t):
    return datetime.fromisoformat(DAY + 'T' + t).replace(tzinfo=SH)


def minute_row(code, minute_dt, price, counter):
    src = minute_dt + timedelta(seconds=20)
    obs = minute_dt + timedelta(seconds=25)
    return dict(trade_date=minute_dt.date(), minute=minute_dt, code=code,
                open=price, high=price + .01, low=price - .01, price=price,
                volume=counter, amount=counter * price * 100,
                source_at=src, batch_id='iso-replay', quality='ok',
                first_source_at=src, first_seen_at=obs, observed_at=obs)


def seed_rows():
    rows = []
    # 600001: fully sampled buckets 09:35..09:50 (labels are exclusive right
    # edges: members of bucket T are T-5..T-1). Prices form a breakout.
    prices = {'09:35': 10.00, '09:40': 10.03, '09:45': 10.08, '09:50': 10.12}
    counter = 1000
    closes = {'09:35': 10.03, '09:40': 10.08, '09:45': 10.12, '09:50': 10.18}
    # sampled_counter needs the preceding-minute baseline (09:29) and a
    # heavier final bucket so the breakout volume ratio (>=1.3x) holds.
    rows.append(minute_row('600001', at('09:29:00'), 10.0, counter))
    for label, o in prices.items():
        start = at(label) - timedelta(minutes=5)
        steps = [100, 100, 100, 100, 500] if label == '09:50' else [100] * 5
        for i in range(5):
            m = start + timedelta(minutes=i)
            p = o if i < 4 else closes[label]
            counter += steps[i]
            rows.append(minute_row('600001', m, p, counter))
    # Prior five sessions for 600001: identical sampled_counter basis so the
    # same-stock fallback can supply volumes for later buckets if needed.
    for d in ('2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10'):
        base = datetime.fromisoformat(d + 'T09:29:00').replace(tzinfo=SH)
        c = 5000
        rows.append(minute_row('600001', base, 10.0, c))
        for label in prices:
            start = datetime.fromisoformat(d + 'T' + label + ':00').replace(tzinfo=SH) - timedelta(minutes=5)
            for i in range(5):
                c += 100
                rows.append(minute_row('600001', start + timedelta(minutes=i), 10.0 + i * .01, c))
    return rows


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='isolated database only')
async def test_readonly_replay_terminals_pit_and_no_writes(tmp_path):
    import replay_dynamic_20261211 as replay
    replay.DAY = DAY
    audits = ['09:51:00', '09:55:00', '10:00:00', '10:05:00', '11:24:00', '11:29:00', '13:00:00']
    try:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_market_minute WHERE code IN ('600001','600002')"))
            await c.execute(text("DELETE FROM wb_paper_signals WHERE code IN ('600001','600002')"))
            await c.execute(text('DELETE FROM wb_sim_audit'))
            await c.execute(text('DELETE FROM order_record WHERE account_id=1'))
            await c.execute(text('DELETE FROM wb_sim_account'))
            for r in seed_rows():
                await c.execute(text("""INSERT INTO wb_market_minute(trade_date,minute,code,open,high,low,price,
                    volume,amount,source_at,batch_id,quality,first_source_at,first_seen_at,observed_at)
                    VALUES(:trade_date,:minute,:code,:open,:high,:low,:price,:volume,:amount,:source_at,
                    :batch_id,:quality,:first_source_at,:first_seen_at,:observed_at)
                    ON CONFLICT (trade_date,minute,code) DO NOTHING"""), r)
            cal = ['2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10', DAY]
            await c.execute(text("""INSERT INTO wb_evidence(api,trade_date,status,payload)
                VALUES('basic_trade_calendar',:d,'ready',CAST(:p AS JSONB))
                ON CONFLICT (api,trade_date) DO UPDATE SET payload=EXCLUDED.payload"""),
                            {'d': DAY, 'p': json.dumps(cal)})
            ev = dict(previous_date='2026-12-10', source_frozen_at='2026-12-10T17:20:00+08:00',
                      opening_eligible=False)
            for code, name in (('600001', '有数据'), ('600002', '无数据')):
                await c.execute(text("""INSERT INTO wb_paper_signals(trade_date,strategy,code,name,evidence,created_at)
                    VALUES(:d,'morning_dynamic_v2',:c,:n,CAST(:e AS JSONB),:at)"""),
                                dict(d=DAY, c=code, n=name, e=json.dumps(ev), at=at('09:30:00')))
            for t in audits:
                await c.execute(text('INSERT INTO wb_sim_audit(day,payload) VALUES(:d,CAST(:p AS JSONB))'),
                                {'d': DAY, 'p': json.dumps({'asof': at(t).isoformat(), 'decisions': []})})
        out = tmp_path / 'replay.json'
        await replay.main(str(out))
        report = json.loads(out.read_text())
        assert report['candidates'] == 2 and report['waiting'] == 0
        by_code = {r['code']: r for r in report['results']}
        # 600002: no data at all -> terminal at 10:00, PIT gaps only, never flips.
        nodata = by_code['600002']['terminal']
        assert nodata['state'] == 'expired' and nodata['issue'] == 'missing_bars'
        assert nodata['terminal_at'] == at('10:00:00').isoformat()
        assert nodata['missing_bars'] and all(g < '10:00' for g in nodata['missing_bars'])
        for entry in by_code['600002']['trail']:
            if entry['at'] >= at('10:00:00').isoformat():
                assert entry['state'] == 'expired'
                assert entry['terminal_at'] == nodata['terminal_at']
        # 600001: qualified breakout confirmed on real sampled buckets; 11:25
        # is refresh only, the first round >= 11:30 absorbs the real terminal.
        good = by_code['600001']
        assert good['terminal']['state'] in ('confirmed', 'expired')
        if good['terminal']['state'] == 'expired':
            assert good['terminal']['terminal_at'] >= at('11:30:00').isoformat()
        else:
            # confirmed at the close: the real verdict, absorbed, never flipped
            assert good['terminal']['terminal_at'] >= at('11:30:00').isoformat()
        pre_close = [e for e in good['trail'] if e['at'] < at('11:30:00').isoformat()]
        assert all(e['state'] != 'expired' for e in pre_close), '11:25 must not freeze judgeable data'
        states = [e['state'] for e in good['trail']]
        assert 'confirmed' in states
        # Replay is read-only: no account row, no fills, audits untouched.
        async with engine.connect() as c:
            assert (await c.execute(text('SELECT count(*) FROM wb_sim_account'))).scalar() == 0
            assert (await c.execute(text('SELECT count(*) FROM order_record'))).scalar() == 0
            assert (await c.execute(text('SELECT count(*) FROM wb_sim_audit'))).scalar() == len(audits)
    finally:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM wb_market_minute WHERE code IN ('600001','600002')"))
            await c.execute(text("DELETE FROM wb_paper_signals WHERE code IN ('600001','600002')"))
            await c.execute(text('DELETE FROM wb_sim_audit'))
            await c.execute(text("DELETE FROM wb_evidence WHERE api='basic_trade_calendar'"))
        await engine.dispose()
