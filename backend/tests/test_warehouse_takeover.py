import importlib.util
from pathlib import Path
import sqlite3
import pytest

spec=importlib.util.spec_from_file_location('takeover',Path(__file__).resolve().parents[2]/'scripts/takeover_warehouse.py')
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_takeover_preserves_tables_and_source_and_skips_empty(tmp_path):
    source=tmp_path/'source';source.mkdir()
    (source/'empty.db').touch()
    with sqlite3.connect(source/'market.db') as c:
        c.execute('CREATE TABLE daily(code TEXT PRIMARY KEY, value REAL)')
        c.execute("INSERT INTO daily VALUES('000001', 12.5)")
    before=(source/'market.db').read_bytes()
    dest=tmp_path/'owned'
    result=module.takeover(source,dest)
    assert [r['status'] for r in result['databases']]==['empty_skipped','owned']
    assert (source/'market.db').read_bytes()==before
    with sqlite3.connect(dest/'market.db') as c:
        assert c.execute('SELECT * FROM daily').fetchone()==('000001',12.5)
    assert (dest/'market.db').stat().st_mode & 0o777 == 0o600
    assert (dest/'manifest.json').stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError):
        module.takeover(source,dest)
    with pytest.raises(ValueError):
        module.takeover(source,source/'nested')


def test_excludes_already_migrated_directory(tmp_path):
    source=tmp_path/'source';(source/'data').mkdir(parents=True)
    (source/'data'/'old.db').touch()
    (source/'empty.db').touch()
    result=module.takeover(source,tmp_path/'owned',exclude=['data'])
    assert [r['relative_path'] for r in result['databases']]==['empty.db']
