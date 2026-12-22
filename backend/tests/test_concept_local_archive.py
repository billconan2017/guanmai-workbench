from datetime import datetime
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import concept_local_archive as archive

DAY = '2026-12-21'
NOW = datetime.fromisoformat(DAY + 'T17:00:00+08:00')
CODE = '000573'
STOCKS = {CODE: '粤宏远A'}


def observation(source, payload, rid=101, at=NOW, names=None):
    return source, rid, at, payload, names or {}


def ranking(code=CODE, **other):
    return dict(code=code, name='粤宏远Ａ', tag={'concept_tag': ['房地产', '房地产']}, **other)


def test_pool_is_scoped_latest_per_api_and_deduplicated():
    class Cursor:
        def execute(self, sql, args):
            assert 'Asia/Shanghai' in sql and 'fetched_at<=' in sql and "status='ready'" in sql
            if 'DISTINCT ON' in sql:
                assert 'fetched_at DESC,id DESC' in sql
                self.rows = [(DAY, api, [{'dm': CODE, 'mc': '粤宏远Ａ'}]) for api in archive.POOLS]
            else:
                self.rows = [(DAY,)]

        def __iter__(self):
            return iter(self.rows)

    assert archive.pool_days(Cursor(), dict(cutoff=NOW, pools=list(archive.POOLS))) == {DAY: STOCKS}


def test_first_rank_receipt_only_and_never_use_next_day_or_mistimed_labels():
    items = [ranking(), ranking('600519'), ranking(date='2026-12-20')]
    data = archive.build(DAY, STOCKS, [
        observation(archive.POPULAR, items, at='2026-12-20T16:00:00+08:00'),
        observation(archive.POPULAR, items, at='2026-12-21T20:00:00+08:00'),
        observation(archive.POPULAR, items, at='2026-12-22T09:00:00+08:00'),
        observation(archive.POPULAR, [ranking(date='2026-12-20')], 98),
        observation(archive.POPULAR, [dict(ranking(), name='重名误匹')], 99),
        observation(archive.POPULAR, items, 100, '2026-12-21T01:33:13Z'),
        observation(archive.POPULAR, items, 101),
    ], {}, NOW)
    assert data == dict(day=DAY, prior={}, hints={CODE: [dict(
        name='房地产', source=archive.POPULAR, at=DAY + 'T09:33:13+08:00', id=100)]})


def test_youzi_requires_a_unique_name_known_at_receipt_and_consistent_times():
    row = dict(leader='粤宏远 Ａ', date=DAY, update_time=DAY + ' 16:00:00', name='城市更新')
    names = {'粤宏远A': {CODE}}
    rows = [row, dict(row, date='2026-12-20', name='昨日'), dict(row, update_time=None, name='不明'),
            dict(row, update_time=DAY + ' 17:01:00', name='未来')]
    data = archive.build(DAY, STOCKS, [
        observation(archive.YOUZI, {'rows': rows}, 87, names={'粤宏远A': {CODE, '600519'}}),
        observation(archive.YOUZI, {'rows': rows}, 88),
        observation(archive.YOUZI, {'rows': rows}, 89, names=names),
    ], {}, NOW)
    assert data['hints'] == {CODE: [dict(source=archive.YOUZI, name='城市更新', id=89, at=NOW.isoformat())]}


def test_liangmai_leader_requires_valid_code_name_and_contemporaneous_board_time():
    lead = dict(lzgdm='000573.SZ', lzgmc='粤宏远Ａ', mc='粤港澳', t=DAY + '15:39:57')
    rows = [lead, dict(lead, t='2026-12-2015:39:57', mc='旧概念'),
            dict(lead, t=DAY + '19:20:00', mc='未来'), dict(lead, lzgmc='另一只', mc='错名')]
    data = archive.build(DAY, STOCKS, [observation(archive.LEADER, rows)], {}, NOW)
    assert data['hints'] == {CODE: [dict(source=archive.LEADER, name='粤港澳', id=101, at=NOW.isoformat())]}


def test_prior_keeps_member_timestamp_and_checks_catalog_timestamp_too():
    class Old:
        def execute(self, sql, params):
            assert 'lm_sector_member' in sql and 'ths_board_member_local' in sql

        def __iter__(self):
            stamp = '2026-06-23 12:41:08'
            yield CODE, 'chgn_1', 'A股-热门概念-城市更新', stamp, stamp, archive.LM
            yield CODE, '885311.TI', '电网', stamp, stamp, archive.THS
            yield CODE, 'chgn_2', '后改名', stamp, '2026-12-22 10:00:00', archive.LM
            yield CODE, 'chgn_3', '当日', NOW, NOW, archive.LM
            yield CODE, 'chgn_4', '无时间', None, stamp, archive.LM
            yield '600519', '885311.TI', '电网', stamp, stamp, archive.THS

    old = archive.legacy(Old(), [CODE])
    data = archive.build(DAY, STOCKS, [], old, NOW)
    assert data['hints'] == {}
    assert data['prior'] == {CODE: [
        dict(key='chgn_1', name='城市更新', source=archive.LM, at='2026-06-23T12:41:08+08:00'),
        dict(key='885311.TI', name='电网', source=archive.THS, at='2026-06-23T12:41:08+08:00')]}


def test_atomic_publish_idempotent_empty_or_interrupted_retry_preserves_file(tmp_path, monkeypatch):
    data = archive.build(DAY, STOCKS, [observation(archive.POPULAR, [ranking()])], {}, NOW)
    assert archive.publish(tmp_path, data) == 'published'
    target = tmp_path / f'{DAY}.local.json'
    assert json.loads(target.read_text()) == data
    assert archive.publish(tmp_path, data) == 'unchanged'
    assert archive.publish(tmp_path, dict(day=DAY, hints={}, prior={})) == 'empty'
    assert archive.publish(tmp_path, dict(day=DAY, hints={}, prior={CODE: [{}]})) == 'kept_previous'

    def fail(*_):
        raise OSError('simulated interruption')

    monkeypatch.setattr('os.replace', fail)
    with pytest.raises(OSError):
        archive.publish(tmp_path, dict(data, prior={CODE: [{}]}))
    assert json.loads(target.read_text()) == data
    assert list(tmp_path.iterdir()) == [target]
