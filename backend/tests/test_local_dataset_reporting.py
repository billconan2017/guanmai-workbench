import json
from datetime import datetime, timedelta

import pytest
import sqlite3
from app.datahub import inventory as inv


def test_daily_extent_counts_older_symbols_separately(tmp_path,monkeypatch):
    monkeypatch.setattr(inv.daily_warehouse,'ROOT',tmp_path)
    monkeypatch.setattr(inv.history_index,'INDEX',tmp_path/'index.sqlite')
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path/'minutes_market'))
    with sqlite3.connect(tmp_path/'daily_unified.sqlite3') as db:
        db.execute('CREATE TABLE series(adjustment TEXT,payload TEXT)')
        db.executemany('INSERT INTO series VALUES(?,?)',[
            ('f','[{"t":"2026-12-07"},{"t":"2026-12-08"}]'),('f','[{"t":"2026-11-27"}]'),
            ('n','[{"t":"2026-12-10"}]')])
    day=inv.disk_counts()[0]
    assert (day['local_rows'],day['codes_through_latest'],day['codes_behind_latest'])==(3,1,1)
    assert day['last_local_at']=='2026-12-08' and day['status']=='partial'


async def test_catalog_and_feed_never_measure_in_the_web_process(tmp_path, monkeypatch):
    from app.chart_feed import period_cache
    from app.routers import chart_feed, workbench
    from app.services import data_browser

    path = tmp_path/'inventory.json'
    monkeypatch.setenv('GUANMAI_INVENTORY_SNAPSHOT', str(path))

    async def base_response():
        return {'items': []}

    async def forbidden():
        pytest.fail('HTTP read triggered inventory compute')

    monkeypatch.setattr(inv, 'measure', forbidden)
    monkeypatch.setattr(data_browser, 'active_catalog', base_response)
    monkeypatch.setattr(chart_feed.collector, 'feed_status', base_response)
    monkeypatch.setattr(period_cache, 'cache_status', lambda: {})

    cold = (await workbench.data_catalog())['local_datasets']
    assert cold == (await chart_feed.feed_status())['datasets']
    assert all(row['snapshot_status'] == 'missing' and row['local_rows'] is None for row in cold)
    assert not path.exists() and not list(tmp_path.iterdir())

    now = datetime.now(inv.SH)
    report = dict(version=1, checked_at=now.isoformat(),
                  datasets=[inv.record(name, 42) for name in inv.NAMES])
    path.write_text(json.dumps(report))
    fresh = (await chart_feed.feed_status())['datasets']
    assert all(row['status'] == 'ready' and row['local_rows'] == 42 for row in fresh)
    assert fresh[0]['checked_at'] == now.isoformat()

    report['checked_at'] = (now - timedelta(days=2)).isoformat()
    path.write_text(json.dumps(report))
    stale = (await workbench.data_catalog())['local_datasets']
    assert all(row['status'] == 'stale' and row['local_rows'] == 42 and
               row['measured_status'] == 'ready' for row in stale)


async def test_failed_nightly_publication_preserves_previous_report(tmp_path, monkeypatch):
    path = tmp_path/'health'/'inventory.json'
    monkeypatch.setenv('GUANMAI_INVENTORY_SNAPSHOT', str(path))
    rows = [inv.record(name, 9) for name in inv.NAMES]

    async def measure():
        return rows

    monkeypatch.setattr(inv, 'measure', measure)
    await inv.publish_snapshot()
    expected = path.read_bytes()
    assert inv.inventory.read()[0]['local_rows'] == 9

    def fail_replace(*_):
        raise OSError('simulated interruption before atomic publication')

    monkeypatch.setattr(inv.os, 'replace', fail_replace)
    rows[0]['local_rows'] = 10
    with pytest.raises(OSError):
        await inv.publish_snapshot()
    assert path.read_bytes() == expected
    assert list(path.parent.iterdir()) == [path]

    path.write_text('{"truncated"')
    assert all(item['status'] == 'unreadable' for item in inv.inventory.read())


def test_daily_extent_reports_long_history_windows_separately(tmp_path,monkeypatch):
    import json
    monkeypatch.setattr(inv.daily_warehouse,'ROOT',tmp_path)
    monkeypatch.setattr(inv.history_index,'INDEX',tmp_path/'index.sqlite')
    # Regression: without env isolation disk_counts() globbed the real warehouse
    # (1.1M parquet files) and blew the test watchdog.
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path/'chart_bars'))
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT',str(tmp_path/'minutes_market'))
    with sqlite3.connect(tmp_path/'daily_unified.sqlite3') as db:
        db.execute('CREATE TABLE series(code TEXT PRIMARY KEY,adjustment TEXT,payload TEXT)')
        db.execute('CREATE TABLE series_windows(id INTEGER PRIMARY KEY,code TEXT,payload TEXT)')
        db.execute("INSERT INTO series VALUES('600036','f',?)",(json.dumps([{'t':'2026-12-10'},{'t':'2026-12-11'}]),))
        db.execute("INSERT INTO series_windows VALUES(1,'600036',?)",(json.dumps([{'t':f'd{i}'} for i in range(500)]),))
    day=inv.disk_counts()[0]
    assert (day['local_rows'],day['window_codes'],day['window_rows'])==(2,1,500)
