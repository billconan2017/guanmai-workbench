from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.services import market_minute_coverage as coverage
from app.services.data_evidence import SH

DAY = '2026-12-10'
NOW = datetime(2026,12,10,9,42,30,tzinfo=SH)


@pytest.mark.parametrize(('n','state'), [(0,'stale'), (999,'stale'), (1000,'partial'),
                                        (3999,'partial'), (4000,'live'), (5587,'live')])
def test_thresholds(n,state):
    assert coverage.coverage_state(n) == state


def test_closed_historical_and_missing_denominator_never_show_live_coverage():
    row = dict(minute=NOW.replace(second=0),source_at=NOW,raw_n=5300,recorded_n=5200,valid_n=5000,fresh_n=4999)
    for day, now, open_day, n, state in [
            (DAY,NOW.replace(hour=12),True,5587,'closed'),
            (DAY,NOW,False,5587,'closed'),
            (DAY,NOW,None,5587,'missing'),
            ('2026-12-09',NOW,True,5587,'archive'),
            (DAY,NOW,True,0,'missing')]:
        out = coverage.describe_coverage(day,now,row,n,open_day)
        assert out['fresh_n'] is None and out['status'] == state
        assert out['universe_n'] == (n or None)


async def test_coverage_sql_excludes_stale_out_of_universe_and_invalid(tmp_path,monkeypatch):
    # Isolated local cluster, no access to application data. Bind only its unique Unix socket.
    if os.geteuid() == 0 or not shutil.which('pg_config'):
        pytest.skip('temporary PostgreSQL requires its local binaries and a non-root user')
    bin_dir = Path(subprocess.check_output(['pg_config','--bindir'],text=True).strip())
    if not (bin_dir/'initdb').is_file():
        pytest.skip('PostgreSQL server binaries not installed')
    data = str(tmp_path/'pg')
    subprocess.run([bin_dir/'initdb','-D',data,'-A','trust','--no-sync'],capture_output=True,check=True)
    subprocess.run([bin_dir/'pg_ctl','-D',data,'-o',f"-k {tmp_path} -c listen_addresses='' -c fsync=off",
                    '-l',str(tmp_path/'pg.log'),'-w','start'],capture_output=True,check=True)
    db = create_async_engine('postgresql+asyncpg:///postgres',connect_args={'host':str(tmp_path)})
    try:
        async with db.begin() as conn:
            await conn.execute(text("""CREATE TABLE wb_market_minute(trade_date date, minute timestamptz,
                code varchar(6), quality varchar(8),source_at timestamptz,observed_at timestamptz, PRIMARY KEY(trade_date,minute,code))"""))
            await conn.execute(text("CREATE VIEW v_minute_ok AS SELECT * FROM wb_market_minute WHERE quality='ok'"))
            await conn.execute(text("""INSERT INTO wb_market_minute (trade_date, minute, code, quality, source_at) VALUES
                ('2026-12-10','2026-12-10 09:39+08','600198','ok','2026-12-10 09:39:51+08'),
                ('2026-12-10','2026-12-10 09:40+08','600198','ok','2026-12-10 09:40:30+08'),
                ('2026-12-10','2026-12-10 09:40+08','000555','ok','2026-12-10 09:40:29+08'),
                ('2026-12-10','2026-12-10 09:40+08','002536','invalid','2026-12-10 09:40:59+08'),
                ('2026-12-10','2026-12-10 09:40+08','399001','ok','2026-12-10 09:40:59+08')"""))
            await conn.execute(text("UPDATE wb_market_minute SET observed_at=source_at"))
            await conn.execute(text("""INSERT INTO wb_market_minute VALUES
                ('2026-12-10','2026-12-10 09:41+08','399001','ok','2026-12-10 09:41:18+08','2026-12-10 09:41:30+08'),
                ('2026-12-10','2026-12-10 09:42+08','600198','ok','2026-12-10 09:42:20+08','2026-12-10 09:43:00+08'),
                ('2026-12-10','2026-12-10 09:40+08','002268','ok','2026-12-10 09:40:35+08','2026-12-10 09:43:00+08')"""))
        monkeypatch.setattr(coverage,'engine',db)
        out = await coverage.latest_coverage(DAY,universe={'600198','000555','002536','002268'},
                                             is_trade_day=True,now=NOW)
        assert [out[k] for k in ('raw_n','recorded_n','valid_n','fresh_n','universe_n')] == [4,3,2,1,4]
        assert out['minute'] == '2026-12-10T09:40:00+08:00'
        assert out['tiers']==dict(ok=2,with_backfill=2,with_repeat=2,minute=out['minute'])
        assert out['source_at'] == '2026-12-10T09:40:30+08:00'
        assert out['raw_minute'] == out['minute']
        # The later index quote can describe raw coverage if the A-share master is absent.
        unknown = await coverage.latest_coverage(DAY,universe=set(),is_trade_day=True,now=NOW)
        assert (unknown['minute'],unknown['raw_minute'],unknown['raw_n']) == (None,'2026-12-10T09:41:00+08:00',1)
        assert (unknown['status'],unknown['fresh_n'],unknown['universe_n']) == ('missing',None,None)
        # Once the delayed A-share batch is actually seen, that minute becomes eligible.
        later = await coverage.latest_coverage(DAY,universe={'600198','000555','002536','002268'},
                                               is_trade_day=True,now=NOW.replace(minute=43,second=0))
        assert (later['minute'],later['fresh_n']) == ('2026-12-10T09:42:00+08:00',1)
    finally:
        await db.dispose()
        subprocess.run([bin_dir/'pg_ctl','-D',data,'-m','smart','-w','stop'],capture_output=True,check=True)
