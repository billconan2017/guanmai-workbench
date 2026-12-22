"""Render the local metadata-only endpoint audit for reading and filtering."""
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.services.data_purpose import purpose

path = Path(sys.argv[1])
report = json.loads(path.read_text())
items = report['items']
labels = {'ready':'有数据','empty':'样本为空','error':'请求失败','untested':'未测试'}
groups = defaultdict(Counter)
for item in items:
    groups[item.get('category','未分类')][item['status']] += 1

lines = [
    '# 量脉接口实测', '',
    f"{report['as_of']} · 已测试 {report['completed']} / {report['total']} 项 · {len(groups)} 类", '',
    '实时行情按源报价时间核对。历史样本按指定证券和日期核对，盘后数据以已发布的榜单为准。', '',
    '## 分类结果', '', '| 分类 | 有数据 | 空 | 失败 | 未测 |', '|---|---:|---:|---:|---:|',
]
for group, counts in sorted(groups.items()):
    lines.append(f"| {group} | {counts['ready']} | {counts['empty']} | {counts['error']} | {counts['untested']} |")
issues = [item for item in items if item['status'] != 'ready']
if issues:
    lines.extend(['', '## 未取得有效数据的接口', '', '| 接口 | 名称 | 结果 | HTTP / 业务码 | 检查次数 |',
                  '|---|---|---|---|---:|'])
    for item in issues:
        lines.append(f"| {item['api']} | {item['name']} | {labels.get(item['status'],item['status'])} | "
                     f"{item.get('http_status') or '—'} / {item.get('code') or '—'} | {1+len(item.get('attempts',[]))} |")
history = [item for item in issues if (item.get('historical_sample') or {}).get('status')=='ready']
for item in history:
    checked=item['historical_sample']
    if checked.get('sample_date') and not checked.get('archived_report'):
        lines.append(f"\n{item['name']}另用 {checked['sample_date']} 复核，历史样本返回 {checked.get('rows_or_keys',0)} 条。")
lines.extend(['', '## 完整清单', '', '| 接口 | 名称 | 网站用途 | 实测 | 返回计数 | 最近源时间或日期 |',
              '|---|---|---|---|---:|---|'])
for item in items:
    use = purpose(item['api'], item)
    lines.append(f"| {item['api']} | {item['name']} | {use['tier']} | {labels.get(item['status'],item['status'])} | "
                 f"{item.get('rows_or_keys',0)} | {item.get('last_source_at') or item.get('last_date') or '未识别'} |")
path.with_suffix('.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')
with path.with_suffix('.csv').open('w',encoding='utf-8-sig',newline='') as f:
    writer = csv.writer(f)
    writer.writerow(['接口','名称','分类','用途分组','系统用途','实测结果','HTTP','业务码','失败类别','返回计数',
                     '计数单位','起始源日期','最近源日期','最近报价时间','检查时间','检查次数','另测历史日期','另测历史计数','样本参数'])
    for item in items:
        use = purpose(item['api'],item)
        writer.writerow([item['api'],item['name'],item['category'],use['tier'],use['purpose'],labels.get(item['status'],item['status']),
                         item.get('http_status'),item.get('code'),item.get('failure_class'),item.get('rows_or_keys'),item.get('count_kind'),
                         item.get('first_date'),item.get('last_date'),item.get('last_source_at'),item.get('tested_at'),
                         1+len(item.get('attempts',[])),(item.get('historical_sample') or {}).get('sample_date'),(item.get('historical_sample') or {}).get('rows_or_keys'),json.dumps(item.get('params',{}),ensure_ascii=False)])
print(report['completed'],report['counts'])
