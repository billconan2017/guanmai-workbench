"""Regression: a collect result carrying native datetimes must not kill the job.

2026-12-11 incident: market_feed.retained() returns the DB-native fetched_at and
execution_desk items carry event created_at. update_job used plain json.dumps,
raised TypeError, and the failure handler serialized the same results and raised
again — leaving wb_jobs stuck in 'running' and blocking every later admission.
"""
import json
import os
import subprocess
import shutil
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.services import workbench as wb
from app.services.data_evidence import SH

STAMP = datetime(2026, 12, 11, 14, 21, 30, tzinfo=SH)


def test_job_results_json_encodes_native_datetimes():
    results = [
        {'api': 'market_snapshot_all', 'status': 'local', 'stale': True, 'fetched_at': STAMP},
        {'api': 'paper_live', 'items': [{'code': '600000', 'observed_at': STAMP}]},
    ]
    encoded = json.loads(wb.job_results_json(results))
    assert encoded[0]['fetched_at'] == STAMP.isoformat()
    assert encoded[1]['items'][0]['observed_at'] == STAMP.isoformat()
    # Plain json.dumps is exactly what crashed the live job.
    with pytest.raises(TypeError):
        json.dumps(results, ensure_ascii=False)


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB') != '1', reason='disposable database only')
async def test_update_job_persists_datetime_results_and_failure_handler_survives(tmp_path, monkeypatch):
    # Isolated cluster; never touches application data (same pattern as test_market_minute_coverage).
    if os.geteuid() == 0 or not shutil.which('pg_config'):
        pytest.skip('temporary PostgreSQL requires its local binaries and a non-root user')
    bin_dir = Path(subprocess.check_output(['pg_config', '--bindir'], text=True).strip())
    if not (bin_dir / 'initdb').is_file():
        pytest.skip('PostgreSQL server binaries not installed')
    data = str(tmp_path / 'pg')
    subprocess.run([bin_dir / 'initdb', '-D', data, '-A', 'trust', '--no-sync'], capture_output=True, check=True)
    subprocess.run([bin_dir / 'pg_ctl', '-D', data, '-o', f"-k {tmp_path} -c listen_addresses='' -c fsync=off",
                    '-l', str(tmp_path / 'pg.log'), '-w', 'start'], capture_output=True, check=True)
    db = create_async_engine('postgresql+asyncpg:///postgres', connect_args={'host': str(tmp_path)})
    monkeypatch.setattr(wb, 'engine', db)
    try:
        async with db.begin() as c:
            await c.execute(text("""CREATE TABLE wb_jobs(id text PRIMARY KEY, status text NOT NULL,
                stage text NOT NULL, trade_date varchar NOT NULL, progress integer NOT NULL DEFAULT 0,
                total integer NOT NULL, results jsonb NOT NULL DEFAULT '[]'::jsonb,
                created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz)"""))
            await c.execute(text("INSERT INTO wb_jobs(id,status,stage,trade_date,total) VALUES('t1','running','live','2026-12-11',11)"))
        results = [{'api': 'market_snapshot_all', 'status': 'local', 'fetched_at': STAMP, 'rows': 7891}]
        await wb.update_job('t1', results, 11)
        async with db.connect() as c:
            row = (await c.execute(text("SELECT status,progress,results FROM wb_jobs WHERE id='t1'"))).mappings().first()
        assert row['status'] == 'running' and row['progress'] == 1
        assert row['results'][0]['fetched_at'] == STAMP.isoformat()
        await wb.update_job('t1', results, 11, True)
        async with db.connect() as c:
            done = (await c.execute(text("SELECT status,finished_at FROM wb_jobs WHERE id='t1'"))).mappings().first()
        assert done['status'] == 'done' and done['finished_at'] is not None
        # The collect() failure handler path: same datetime-bearing results plus an error entry.
        async with db.begin() as c:
            await c.execute(text("UPDATE wb_jobs SET status='running',finished_at=NULL WHERE id='t1'"))
        results.append({'status': 'error', 'message': '采集未完成，请检查数据源状态、日期和数据库'})
        async with db.begin() as c:
            await c.execute(text("UPDATE wb_jobs SET status='failed',results=CAST(:r AS JSONB),finished_at=now() WHERE id=:id"),
                            {'id': 't1', 'r': wb.job_results_json(results)})
        async with db.connect() as c:
            failed = (await c.execute(text("SELECT status,jsonb_array_length(results) FROM wb_jobs WHERE id='t1'"))).first()
        assert failed == ('failed', 2)
    finally:
        await db.dispose()
        subprocess.run([bin_dir / 'pg_ctl', '-D', data, '-m', 'smart', '-w', 'stop'], capture_output=True, check=True)
