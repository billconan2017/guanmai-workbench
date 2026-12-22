import json
import sqlite3

from app.services import period_sources as sources


def test_stock_generation_ignores_other_symbols_and_detects_equal_length_same_timestamp_edits(tmp_path):
    path=tmp_path/'daily.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript("""
          CREATE TABLE series(code primary key,adjustment,fetched_at,endpoint,payload);
          CREATE TABLE series_windows(id integer primary key,code,fetched_at,endpoint,payload);
          CREATE TABLE checks(start,end,code,status,detail,checked_at);
          INSERT INTO series VALUES('600198','f','at','vip','111'),('000555','f','at','vip','222');
          INSERT INTO series_windows VALUES(1,'600198','at','vip','window');
          INSERT INTO checks VALUES('lo','hi','600198','ready','origin','at');
        """)
        original=sources._stock_digest(path,'600198')
        for sql in ("UPDATE series SET payload='333' WHERE code='000555'",
                    "INSERT INTO checks VALUES('lo','hi','000555','ready','change','at')"):
            db.execute(sql);db.commit()
            assert sources._stock_digest(path,'600198')==original
        for sql in ("UPDATE series SET payload='222' WHERE code='600198'",
                    "UPDATE series_windows SET payload='amends' WHERE code='600198'",
                    "UPDATE checks SET detail='amends' WHERE code='600198'",
                    "DELETE FROM series_windows WHERE code='600198'"):
            db.execute(sql);db.commit()
            changed=sources._stock_digest(path,'600198')
            assert changed!=original
            original=changed


def test_decoded_partition_detects_replacement_and_still_checks_generation(tmp_path):
    day='2026-12-10'
    path=tmp_path/'600198'/'day'/(day+'.json')
    path.parent.mkdir(parents=True)
    def put(value):
        data=dict(version=sources.VERSION,code='600198',day=day,variants={'f.latest':dict(revision=['r'],body={'value':value})})
        temp=path.with_suffix('.pending');temp.write_text(json.dumps(data));temp.replace(path)
    put(1)
    assert sources._read(path,'f.latest',['r'])=={'value':1}
    assert sources._read(path,'f.latest',['wrong']) is None
    put(2)
    assert sources._read(path,'f.latest',['r'])=={'value':2}


def test_reader_version_bump_invalidates_stale_cached_variants(tmp_path):
    day='2026-12-10'
    path=tmp_path/'600198'/'day'/(day+'.json')
    path.parent.mkdir(parents=True)
    stale=dict(version=sources.VERSION-1,code='600198',day=day,
               variants={'f.latest':dict(revision=['r'],body={'value':1})})
    path.write_text(json.dumps(stale))
    # Same generation fingerprint, but written by an older reader version: rebuild.
    assert sources._read(path,'f.latest',['r']) is None
