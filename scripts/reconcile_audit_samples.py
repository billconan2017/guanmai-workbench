"""Recheck an already completed gateway audit against its exact saved receipts. No network access."""
import argparse
from collections import Counter
from pathlib import Path
import json

from audit_all_endpoints import atomic, compare_dates, failure
from app.services.audit_samples import normalized, reconcile_sample, root


def correct(row, folder):
    api = row['api']
    signed = row.get('local_sample') or {}
    received = signed.get('received_at')
    if not received or not (api.startswith(('market_tick_', 'finance_')) or api == 'auction_one_word_limit'):
        return False
    for path in (folder / api).glob('*.json'):
        packet = json.loads(path.read_bytes())
        if packet.get('api') != api or packet.get('fetched_at') != received or normalized(packet['params']) != normalized(row['params']):
            continue
        value = reconcile_sample(packet)
        if value.get('failure_class'):
            row.update(status=value['status'],rows_or_keys=0,count_kind='empty',fields=[],reason=value['reason'],failure_class=value['failure_class'])
            row['local_sample']={**signed,'rows':0,'total_rows':0}
        elif value.get('verified_zero'):
            row.update(status='empty', rows_or_keys=0, count_kind='records', reason='上游成交榜已发布零只',
                       verified_zero=True, auction_counts=value['auction_counts'])
            row['local_sample'] = {**signed, 'rows':0, 'total_rows':0}
        elif value.get('verified_list'):
            row.update(status='ready', rows_or_keys=value['total_rows'], count_kind=value['count_kind'],
                       auction_counts=value['auction_counts'])
        elif value.get('retained_date_range'):
            row.update(retained_date_range=value['retained_date_range'], source_date_basis=value['source_date_basis'])
            if value.get('first_date') and value.get('last_date'):
                row.update(first_date=value['first_date'], last_date=value['last_date'])
                compare_dates(row,row['sample_date'])
        else:
            continue
        row['reconciliation_source'] = 'retained_exact_receipt'
        return True
    return False


def reconcile(report, folder):
    if report.get('running') is not False or report['total'] != len(report['items']) or report['completed'] != report['total']:
        raise ValueError('只能核对已完成的全量审计')
    changed = []
    for row in report['items']:
        for attempt in (*row.get('attempts', []), row):
            if attempt.get('status')=='error' and attempt.get('code') in ('network_error','transport_error','timeout','deadline_exceeded') and attempt.get('http_status') is None:
                attempt['failure_class']=failure(None,attempt['code'])
                attempt['reason']='未收HTTP响应 · '+attempt['code']
            if correct(attempt,folder):
                changed.append(attempt['api'])
    report['counts'] = dict(Counter(row['status'] for row in report['items']))
    report['receipt_recheck'] = {'scope':'已保存且参数和收件时刻一致的原始样本','wire_calls':0,
                                 'corrected_apis':sorted(set(changed))}
    return report


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report',type=Path)
    parser.add_argument('--samples',type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args()
    report=reconcile(json.loads(args.report.read_text()), args.samples or root())
    atomic(args.output,report)
    print(json.dumps({'completed':report['completed'],'counts':report['counts'],**report['receipt_recheck']},ensure_ascii=False))
