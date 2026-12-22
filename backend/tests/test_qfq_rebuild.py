import json
from contextlib import closing
import pytest

from app.services import qfq_rebuild as q, daily_warehouse as daily


def bar(d, price):
    return dict(t=d,o=price,h=price,l=price,c=price,v=1,a=price)


def test_qfq_replacement_archives_original_and_rechecks_all_dates(tmp_path,monkeypatch):
    monkeypatch.setattr(daily,'ROOT',tmp_path)
    original=json.dumps([bar('2026-09-21',20)],indent=2)
    with closing(daily.connect()) as db:
        db.execute('INSERT INTO series VALUES(?,?,?,?,?)',('000001','f','old','legacy',original))
        db.commit()
        recent={'2026-12-08','2026-12-09'}
        rows={d:bar(d,17) for d in recent|{'2026-09-21'}}
        with pytest.raises(ValueError,match='uncovered'):
            q.publish(db,'000001',recent,{d:v for d,v in rows.items() if d!='2026-12-08'},set(),'new','2026-12-08','2026-12-09','vip')
        assert db.execute('SELECT payload FROM series').fetchone()[0]==original
        for _ in range(2):
            assert q.publish(db,'000001',recent,rows,set(),'new','2026-12-08','2026-12-09','vip')==3
        assert [r[0] for r in db.execute('SELECT payload FROM series_windows')]==[original]
        assert json.loads(db.execute('SELECT payload FROM series').fetchone()[0])[0]['c']==17


def test_overlapping_chunks_must_match_and_receipts_match_request():
    base=bar('2026-12-10',12)
    with pytest.raises(ValueError,match='symbol'):
        q.checked_rows([{**base,'code':'600198'}],'000001','2026-12-10')
    with pytest.raises(ValueError,match='overlap'):
        q.join_chunks({base['t']:base},{base['t']:bar(base['t'],13)})


def test_multiyear_queue_includes_sh_sz_bj_and_ignores_already_long_primary(tmp_path,monkeypatch):
    from app.services import qfq_archive
    monkeypatch.setattr(daily,'ROOT',tmp_path)
    monkeypatch.setenv('GUANMAI_DAILY_CSV_ROOT',str(tmp_path/'archives'))
    codes={'600001','000001','920001','000002'}
    with closing(daily.connect()) as db:
        for code in codes:
            archive=qfq_archive.path_for(code)
            archive.parent.mkdir(parents=True)
            archive.write_text('日期,股票代码,收盘\n2017-10-10,'+code+',7.00\n2026-07-17,'+code+',9.00\n')
            db.execute('INSERT INTO series VALUES(?,?,?,?,?)',(code,'f','at','api',json.dumps([bar('2017-10-10',11),bar('2026-07-17',11)] if code=='000002' else [bar('2024-08-29',11)])))
        plan=qfq_archive.plan(db,codes,'2026-12-10')
        assert set(plan['eligible'])=={'600001','000001','920001'}
        assert qfq_archive.archive_dates('000001','2026-12-10')=={'2017-10-10','2026-07-17'}


def test_signed_qfq_is_tagged_without_writing_the_positive_price_warehouse():
    with pytest.raises(ValueError,match='signed_qfq_prices'):
        q.checked_rows([bar('2001-08-27',-3.08)],'600519','2026-12-10')



def test_recent_two_bar_primary_must_request_the_entire_missing_target_window():
    required = {'2026-10-20', '2026-12-10'}
    assert q.request_start('2026-12-09', required, '2024-09-22') == '2026-10-20'
    assert q.request_start('1998-10-21', required, '2024-09-22') == '1998-10-21'
    assert q.request_start(None, required, '2024-09-22') == '2024-09-22'
    assert q.retry_truncated_request('2026-12-09', required, 'uncovered dates: 2026-10-20')
    assert not q.retry_truncated_request('2026-12-09', required, 'full_target: uncovered dates: 2026-10-20')
    assert not q.retry_truncated_request('1998-10-21', required, 'uncovered dates: 2026-10-20')
