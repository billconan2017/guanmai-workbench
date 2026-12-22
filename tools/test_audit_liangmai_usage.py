"""Regression checks for the read-only catalog export."""
import csv
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import audit_liangmai_usage as export

DAY = '2026-12-11'


def test_audit_evidence_and_current_visibility_are_independent():
    contracts = {'flow_sector_map': {'category': '资金流向'}, 'kline_history': {'category': '行情'}}
    metadata = {'flow_sector_map': {'category': '资金流向', 'name': '概念资金'}}
    audit = {'as_of': DAY, 'items': [
        {'api': 'flow_sector_map', 'status': 'error', 'http_status': 502, 'reason': 'do not copy',
         'params': {'private': 'hidden'}, 'rows_or_keys': 0}]}
    catalog = {'audit_as_of': DAY, 'items': [
        {'api': 'flow_sector_map', 'audit': {'status': 'historical', 'sample_date': '2026-12-08'}}],
        'without_sample': [{'api': 'kline_history'}], 'disabled': []}
    rows = export.build_rows(contracts, metadata, audit, catalog, DAY, {})
    by_api = {r[1]: dict(zip(export.FIELDS, r)) for r in rows}
    assert 'hidden' not in str(rows) and 'do not copy' not in str(rows)
    prior = by_api['flow_sector_map']
    assert prior['正式审计'] == '调用失败' and prior['当前目录'] == '仅历史样本'
    assert prior['历史回溯依据'] == '仅留存快照'
    assert prior['归档来源文件'] == '' and prior['面板回执远程次数'] == ''
    bars = by_api['kline_history']
    assert bars['建议优先级'].startswith('P0') and bars['当前目录'] == '暂无样本'
    assert bars['正式审计'] == '兼容接口未列入本轮'
    catalog['audit_as_of'] = '2026-12-10'
    with pytest.raises(ValueError, match='审计'):
        export.build_rows(contracts, metadata, audit, catalog, DAY, {})


def test_intraday_deferred_attempt_is_not_a_remote_call(tmp_path):
    slot = tmp_path / 'snapshots' / DAY / 'intraday' / '0935'
    slot.mkdir(parents=True)
    (slot / 'capital-flow-attempt.json').write_text(json.dumps({'source_receipts': {
        'flow_csrc_industry': {'remote_calls': 0, 'source': 'deferred'},
        'flow_sector_map': {'source': 'gateway'}}}))
    evidence = export.local_evidence(tmp_path, DAY)
    assert evidence['flow_csrc_industry'] == {'rounds': 1, 'calls': 0}
    assert evidence['flow_sector_map']['missing_calls']
    assert export.visibility({'verified_zero': True, 'details_verified': True}) == '已核验零事件'


def test_csv_safe_atomic_replacement(tmp_path):
    output = tmp_path / 'usage.csv'
    row = [''] * len(export.FIELDS)
    row[1] = 'a'
    export.write_csv(output, [row])
    original = output.read_bytes()
    assert original.startswith(b'\xef\xbb\xbf')
    with output.open(encoding='utf-8-sig') as stream:
        assert list(csv.reader(stream)) == [export.FIELDS, row]
    for bad in (' =HYPERLINK()', 'authorization', 'unexpected\nline'):
        row[2] = bad
        with pytest.raises(ValueError, match='脱敏'):
            export.write_csv(output, [row])
        assert output.read_bytes() == original
