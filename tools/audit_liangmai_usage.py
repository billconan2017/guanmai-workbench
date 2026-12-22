"""Export a read-only usage matrix from 8899 and local evidence.

.venv/bin/python tools/audit_liangmai_usage.py --day 2026-12-11 --output ~/.local/share/guanmai/research/api-inventory.csv
--day selects the receipt partitions. The audit and directory have independent dates.
No vendor requests, raw response bodies, query parameters or portfolio data are exported.
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import date, datetime
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.services.data_purpose import purpose
from app.services.market_panels import ARCHIVE_ONLY, PANEL_SOURCES, panel_sources

WAREHOUSE = Path.home() / '.local/share/guanmai/warehouse'
PANELS = {api: panel for panel in PANEL_SOURCES for live in (False, True)
          for api in panel_sources(panel, intraday=live)}
ROUTES = {'lhb-daily': '龙虎榜与席位', 'auction-review': '竞价与抢筹', 'capital-flow': '资金与板块',
          'mood-snapshot': '情绪与股池', 'intraday-monitor': '盘中异动'}
COMPATIBLE = {'kline_history': '个股历史 K 线', 'idx_bars_history': '指数历史 K 线'}
# These are development priorities. A P0 item must still pass the applicable live session checks.
CRITICAL = {
    'basic_trade_calendar': ('交易日历', '盘前核对休市与下一交易日'),
    'basic_stock_list': ('市场覆盖分母', '盘前核对上市与退市范围'),
    'basic_st_list': ('风险名单', '盘前核对生效日'),
    'market_snapshot_all': ('全市场主源', '早午盘核对真实源时间、重复与新鲜覆盖'),
    'market_quote_all': ('全市场备用', '连续交易时段核对切换、冷却与恢复'),
    'market_quote_multi': ('候选批量报价', '09:15–09:25 核对实收、新鲜与有效字段，盘中核对持仓'),
    'market_quote': ('单股核对', '连续交易时段核对报价时点'),
    'market_five': ('盘口辅助', '连续交易时段核对档位与源时间'),
    'kline_vip_history': ('个股原生 1 分钟', '盘中核对缺口，盘后分段对账'),
    'kline_history': ('个股 5 分钟主源', '盘中核对到达时间，盘后核对完整桶'),
    'kline_history': ('日线及个股 5 分钟备用', '盘后核对复权与主备一致性'),
    'idx_bars_history': ('指数 5 分钟及日线', '盘后分别核对指数代码和频率'),
    'kline_stop_price_history': ('涨跌停价核对', '开盘前核对交易日与适用范围'),
    'auction_morning_grab_amount': ('抢筹金额', '09:26 核对最终撮合'),
    'auction_morning_sector_pro': ('竞价板块', '09:26 核对板块代码与数量'),
    'stockpool_limit_up': ('涨停池', '盘中与收盘分别核对封板记录'),
    'stockpool_broken_board': ('炸板池', '盘中与收盘分别核对炸板记录'),
}
AUDIT = {'ready': '有业务样本', 'empty': '空样本', 'error': '调用失败'}
CHECK = {'contains_requested': '含请求日', 'other_dates': '仅其他日期',
         'unverified': '日期待核', 'not_date_scoped': '不按请求日核验'}
VISIBLE = {'ready': '有样本', 'local': '本地回执', 'historical': '仅历史样本'}
FIELDS = ['建议优先级', '接口别名', '名称', '分类', '用途分层', '建议去向', '用途或主备角色',
          '历史回溯依据', '正式审计', 'HTTP', '审计样本量', '计数单位', '日期核验', '样本最新日期',
          '审计实测时间', '当前目录', '目录样本日', '目录核验时间', '面板调度配置', '证据交易日',
          '盘中面板回执数（含延后）', '面板回执远程次数', '归档来源文件', '归档内回执时间',
          '分钟仓抽样来源证据', '缺口与待验', '使用限制']


def read_local(path):
    # No redirects or proxy discovery; these endpoints return existing metadata only.
    if path not in ('interface-audit', 'data-catalog'):
        raise ValueError('未知本机审计入口')
    client = HTTPConnection('127.0.0.1', 8899, timeout=15)
    try:
        client.request('GET', '/api/workbench/' + path)
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError(f'本机 {path} 返回 {response.status}')
        return json.load(response)
    finally:
        client.close()


def time_value(raw):
    if not raw:
        return ''
    return datetime.fromisoformat(str(raw)).isoformat() if len(str(raw)) > 10 else date.fromisoformat(str(raw)).isoformat()


def local_evidence(warehouse, day):
    folder = warehouse / 'snapshots' / day
    evidence = defaultdict(dict)
    for panel in PANEL_SOURCES:
        path = folder / (panel + '_eod.parquet')
        if not path.is_file():
            path = folder / (panel + '.parquet')
        if path.is_file():
            parquet = pq.ParquetFile(path)
            if (parquet.schema_arrow.metadata or {}).get(b'day') != day.encode():
                raise ValueError(f'快照元数据日期不符 {path.name}')
            for rec in parquet.read(columns=['api', 'fetched_at']).to_pylist():
                evidence[rec['api']].update(file=path.name, receipt=time_value(rec['fetched_at']))
    members = folder / 'auction-members.parquet'
    if members.is_file():
        rows = pq.ParquetFile(members).read(columns=['day','board','source','received_at','complete']).to_pylist()
        if not rows or any(r['day'] != day or r['source'] != 'auction_morning_sector_members_pro' for r in rows):
            raise ValueError('竞价成员回执错日或来源不明')
        evidence['auction_morning_sector_members_pro'].update(
            file=members.name, receipt=time_value(max(r['received_at'] for r in rows)),
            bars=[f"竞价榜 {sum(r['complete'] for r in rows)} 个板块已核验"])
    for f in (folder / 'intraday').glob('*/*-attempt.json'):
        for api, receipt in json.loads(f.read_text()).get('source_receipts', {}).items():
            entry = evidence[api]
            entry['rounds'] = entry.get('rounds', 0) + 1
            calls = receipt.get('remote_calls')
            if calls is None:
                entry['missing_calls'] = True
            else:
                entry['calls'] = entry.get('calls', 0) + int(calls)
    for store, example in [('index_bars', '000001-5m'), ('chart_bars', '600198-1m'), ('chart_bars', '600198-5m')]:
        path = warehouse / store / ('date=' + day) / (example + '.parquet')
        if path.is_file():
            records = pq.ParquetFile(path).read(columns=['source'])['source'].to_pylist()
            for api, amount in Counter(records).items():
                evidence[api].setdefault('bars', []).append(f'{example} {amount}行')
    return evidence


def history_label(api, audit):
    if api in ARCHIVE_ONLY:
        return '仅留存快照'
    keys = set(audit.get('history_parameters', []))
    if 'year' in keys:
        return '可按报告期查询' if 'quarter' in keys else '按年查询'
    if keys or api in COMPATIBLE:
        return '支持日期参数，历史范围待核'
    return '未见日期参数，按留存核验'


def visibility(sample):
    if sample.get('verified_zero') and sample.get('details_verified'):
        return '已核验零事件'
    return VISIBLE.get(sample.get('status'), '待核')


def priority(api, tier, problem):
    if api in CRITICAL:
        return 'P0 交易数据核验'
    if problem:
        return 'P3 补证复测'
    if tier in ('备用重复', '非A股常用'):
        return 'P3 备用或专项'
    return 'P1 联动与复盘' if tier in ('短线核心', '复盘补充') or api in PANELS else 'P2 按需研究'


def build_rows(contracts, metadata, audit, directory, day, evidence):
    checks = {r['api']: r for r in audit['items']}
    samples = {r['api']: r['audit'] for r in directory['items']}
    hidden = {r['api']: label for section, label in [('disabled', '停用'), ('without_sample', '暂无样本')]
              for r in directory[section]}
    if set(contracts) != set(samples) | set(hidden) or samples.keys() & hidden.keys():
        raise ValueError('目录与本地代码版本不一致')
    if audit['as_of'] != directory['audit_as_of'] or audit.get('running'):
        raise ValueError('审计正在更新，请待完成后复核')
    variants = {r['api']: r['variant'] for r in audit.get('disabled_variants', [])}
    rows = []
    for api, contract in contracts.items():
        meta = metadata.get(api) or {'name': COMPATIBLE.get(api, api), 'category': contract['category']}
        policy = purpose(api, meta)
        tier = policy['tier']
        check = checks.get(api, {})
        sample = samples.get(api, {})
        proof = evidence.get(api, {})
        panel = PANELS.get(api, '')
        destination = ROUTES.get(panel, meta['category'])
        role, verify = CRITICAL.get(api, (policy['purpose'], ''))
        if api in ('flow_csrc_industry', 'flow_sector_map'):
            destination = '板块与竞价 · 3/5/10 日资金对照'
        if api == 'auction_morning_sector_members_pro':
            panel, destination = 'auction-members', '板块与竞价 · 当日竞价成员'
        issues = []
        if api in hidden:
            issues.append(hidden[api])
        if check.get('status') == 'error':
            issues.append('最近正式审计失败')
        if panel and not proof.get('file'):
            issues.append('该日面板归档未见此来源')
        if proof.get('missing_calls'):
            issues.append('远程次数不完整')
        if verify:
            issues.append(verify)
        restriction = policy['policy']
        if api in variants:
            restriction += '。停用变体 ' + variants[api]
        missing = '兼容接口未列入本轮' if api in COMPATIBLE else '未核验'
        unit = check.get('count_kind')
        rows.append([
            priority(api, tier, api in hidden or check.get('status') == 'error'), api,
            meta['name'], meta['category'], tier, destination, role, history_label(api, check),
            AUDIT.get(check.get('status'), missing), int(check.get('http_status') or 0) or '',
            int(check['rows_or_keys']) if check.get('rows_or_keys') is not None else '',
            unit if unit in ('records', 'single_record', 'keys', 'empty', 'fields', 'object_keys') else '',
            CHECK.get(check.get('date_check'), '未核验'), time_value(check.get('last_date')),
            time_value(check.get('tested_at')), hidden.get(api, visibility(sample)),
            time_value(sample.get('sample_date')), time_value(sample.get('tested_at')),
            panel, day, proof.get('rounds', ''), '' if proof.get('missing_calls') else proof.get('calls', ''),
            proof.get('file', ''), proof.get('receipt', ''), '、'.join(proof.get('bars', [])),
            '。'.join(issues), restriction])
    return sorted(rows, key=lambda r: (r[0], r[3], r[1]))


def write_csv(output, rows):
    if len({r[1] for r in rows}) != len(rows) or any(len(r) != len(FIELDS) for r in rows):
        raise ValueError('重复接口或列数异常')
    for row in rows:
        for value in row:
            if re.search(r'(?i)[\r\n\t]|^\s*[=@+\-]|token|password|secret|authorization|api[_-]?key|https?://|ghp_|sk-[\w-]{15,}', str(value)):
                raise ValueError('导出字段不符合脱敏要求')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8-sig', newline='', dir=output.parent, delete=False) as f:
        try:
            writer = csv.writer(f)
            writer.writerow(FIELDS)
            writer.writerows(rows)
            f.flush()
            os.replace(f.name, output)
        finally:
            Path(f.name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', type=date.fromisoformat, help='交易日，默认取最近正式审计样本日')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.suffix.lower() != '.csv':
        parser.error('输出必须是 CSV 文件')
    root = ROOT / 'backend/app/liangmai'
    contracts = json.loads((root / 'catalog.json').read_text())['endpoints']
    research = json.loads((root / 'research_catalog.json').read_text())['endpoints']
    audit = read_local('interface-audit')
    directory = read_local('data-catalog')
    day = (args.day or date.fromisoformat(audit['sample_date'])).isoformat()
    rows = build_rows(contracts, research, audit, directory, day, local_evidence(WAREHOUSE, day))
    write_csv(args.output, rows)
    print(json.dumps({'day': day, 'total': len(rows), 'audit': Counter(r[8] for r in rows),
                      'catalog': Counter(r[15] for r in rows), 'priority': Counter(r[0] for r in rows),
                      'panel_archived': sum(bool(r[22]) for r in rows)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
