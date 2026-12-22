"""Render the completed local exit comparison with all groups and exclusions."""
import json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]/'data/research'
r=json.loads((ROOT/'exit_study.json').read_text())
if not r.get('complete'):raise SystemExit('Study incomplete')
pct=lambda v:'—' if v is None else f'{v:+.3f}%'
policies={p['id']:p for p in r['policies']}
def label(key):
 p=policies[key]
 return f"固定{p['hold']}日收盘" if key.startswith('close_') else f"最多{p['hold']}日 / 止盈{str(p['target'])+'%' if p['target'] is not None else '无'} / 止损3%"
lines=['# 持有期与冲高退出研究','',f"数据截止 {r['asof']}；{len(r['samples'])}条去重入场候选，20种预设退出组合。",'',
'结论：当前共同样本只有主策略历史重建1笔、对照历史重建2笔；无法据此认定最佳天数或稳定盈利。5%止盈可以避免部分冲高回落，同时也会截断强势股后续涨幅；-3%止损不能约束隔夜低开造成的损失。','',
'主策略历史重建沿用原5只池，不能直接代表当前30只观察池v2。以下全部为费用后条件参考，未证明逐笔成交。冻结漏选假设与历史重建分组展示，不是实盘业绩。','',
'买入后第1交易日才可退出。止盈/止损相对买入参考价，双触价5分钟线按止损优先；缺少分钟线、停牌、除权断裂、单价K线、卖出触及跌停分别处理。时间是5分钟区间终点标记，不是逐笔触发时间。','',
'每笔独立1万元，100股整数手，佣金万三最低5元、双向过户费各0.001%、卖出印花税0.05%、双向滑点各0.1%；不复利、不假定无缝换股。','']
for group in sorted({s['group'] for s in r['summary']}):
 rows=[s for s in r['summary'] if s['group']==group]
 lines += [f'## {group}', '', f"共同完整窗口样本 {rows[0]['common_count']} / 该组候选 {rows[0]['total']}。有卖出受阻的方案不计算整组均值，保留受阻样本，不以零收益替代。", '',
 '| 退出方案 | 共同样本参考均值 | 共同样本受阻 | 同根先后不明 | 共同样本涨跌停证据不全 |', '|---|---:|---:|---:|---:|']
 for s in rows:lines.append(f"| {label(s['policy'])} | {pct(s['reference_mean_net_pct'])} | {s['blocked_count']} | {s['ambiguous']} | {s['missing_limit_checks']} |")
 lines += ['']
lines += ['## 逐只对照', '', '| 入场日 / 标的 | 分组 | 固定1日 | 固定2日 | 固定3日 | 固定5日 | 最多2日，+5%/-3% |', '|---|---|---:|---:|---:|---:|---:|']
status={'unknown':'缺数据','pending':'未到期','unaffordable':'预算不足','blocked':'卖出受阻'}
for s in r['samples']:
 paths={p['policy']:p for p in s.get('paths',[])}
 def value(key):
  p=paths.get(key,{})
  return pct(p.get('net_pct')) if p.get('status')=='reference' else status.get(p.get('status'),s.get('excluded','—'))
 lines.append(f"| {s['day']} {s['name']} {s['code']} | {'、'.join(s['groups'])} | "+' | '.join(value(k) for k in ['close_1','close_2','close_3','close_5','h2_tp5_sl3'])+' |')
lines += ['', '## 下一阶段', '',
'将“最多2个交易日、+5%止盈、-3%止损”保留为纸面对照参数，和原固定退出结果并行比较，尚未替换实时规则。需要更多完整、独立的后续样本再评判。',
'卖出后资金回到待选状态；新标的仍需满足竞价、承接、可成交核验及10点前入场窗口。过了窗口则等待下一交易日，不假定每次退出后都有合格新标的。',
'规则出处：[上交所2026年交易规则](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)。', '']
path=ROOT/'exit_study_report.md';path.write_text('\n'.join(lines));print(path)
