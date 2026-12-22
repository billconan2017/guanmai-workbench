"""Render privately captured rejection audits; no network or production DB writes.

Input: data/research/rejection_audit_YYYYMMDD.json from frozen-batch audits.
Outputs stay in ignored data/research. Price-space estimates never count as fills.
"""
import json
from pathlib import Path
from collections import Counter

ROOT = Path(__file__).resolve().parents[1] / 'data/research'
TIMES = [('09:35', '09:40'), ('09:40', '09:45'), ('09:45', '09:50'), ('09:50', '09:55')]


def reference_net(entry, exit_price):
    """Independent 10k notional, round lots, same cost assumptions as replay v1."""
    shares = int(10000 / entry / 100) * 100
    def cost(n):
        gross = n * entry
        return gross + max(5, gross * .0003) + gross * .00101
    while shares and cost(shares) > 10000:
        shares -= 100
    if not shares:
        return None
    gross = shares * exit_price
    proceeds = gross - max(5, gross * .0003) - gross * .00151
    return round((proceeds / cost(shares) - 1) * 100, 3)


def main():
    audits = [json.loads(p.read_text()) for p in sorted(ROOT.glob('rejection_audit_????????.json'))]
    audits = [r for r in audits if r.get('complete')]
    lines = ['# 淘汰与错过复核', '',
             '基于前晚真实冻结观察池及当日对照入选；不覆盖未进观察池的所有股票，不改写历史执行记录。', '',
             '**判定口径：**竞价未覆盖≠规则淘汰；盘中上行≠T+1盈利；缺少涨跌停核验的价格比较不计胜率。', '',
             '时间比较使用下一根5分钟K线开盘价作为参考。09:35仅为理想无延迟场景，实际当时是否收到K线另看事件时间。', '',
             '统一费用：每笔独立1万元、100股整数手、佣金万三最低5元、双向过户费0.001%、卖出印花税0.05%、双向滑点各0.1%。这些是研究假设；均值不是账户收益。', '']
    summary = {'days': [], 'note': '价格空间及费用压力估计；非真实成交，未核验样本不得统计为胜率。'}
    for audit in audits:
        day = audit['day']; items = audit['items']; obs = [x for x in items if x['in_observation']]
        lines += [f'## {day}', '', f"观察池 {len(obs)} 只，对照补充 {len(items)-len(obs)} 只；竞价接口 {audit['auction_rows']} 条；行情截止 {max((x['last_time'] or '' for x in items), default='未知')}。",
                  f"观察池竞价未覆盖 {sum(x['auction_reason']==['竞价排行未覆盖'] for x in obs)} 只。", '',
                  '| 标的 | 范围 | 竞价原因 | 9:35承接 | 9:40→末点价格变化 | 次交易日收盘价格变化 | 扣费参考 |',
                  '|---|---|---|---|---:|---:|---:|']
        detail = []
        for item in items:
            bars = {x['time']: x for x in item['bars']}; entry = bars.get('09:45', {}).get('o')
            next_day = next((d for d in sorted(audit.get('calendar', [])) if d > day), None)
            # Use the trading calendar; never skip a missing next-session bar.
            daily = [x for x in item.get('daily_bars', []) if x['t'] == next_day]
            exit_bar = daily[0] if daily else None
            gross = round((exit_bar['c']/entry-1)*100,3) if exit_bar and entry else None
            net = reference_net(entry,exit_bar['c']) if gross is not None else None
            fmt = lambda x: '—' if x is None else f'{x:+.3f}%'
            lines.append(f"| {item['name']} {item['code']} | {'观察池' if item['in_observation'] else '对照'} | {'；'.join(item['auction_reason'])} | {'通过' if item['gate']=='confirmed' else '不通过' if item['gate']=='rejected' else '缺数据'} | {fmt(item['change_from_0940'])} | {fmt(gross)} | {fmt(net)} |")
            timing = []
            for at,end in TIMES:
                bar = bars.get(end)
                confirmation = bars.get('09:35' if at <= '09:40' else at)
                first = bars.get('09:35')
                passed = bool(confirmation and first and confirmation['c'] > first['o'])
                timing.append({'time':at,'confirmation_passed':passed,
                    'reference_net_pct':reference_net(bar['o'],exit_bar['c']) if bar and exit_bar else None,
                    'single_price_bar':bar['h']==bar['l'] if bar else None,
                    'status':'unverified_limits' if exit_bar else 'pending_exit'})
            detail.append({'code':item['code'],'name':item['name'],'in_observation':item['in_observation'],
                           'auction_reason':item['auction_reason'],'gate':item['gate'],
                           't1_reference_gross_pct':gross,'t1_reference_net_pct':net,'timing':timing})
        lines += ['', '表内末点变化和次日变化均相对09:40参考价；扣费参考是假设可成交后的价格空间，不是已确认收益。未通过规则的标的不因此补造买入。', '']
        if any(x['t1_reference_net_pct'] is not None for x in detail):
            lines += ['同一批观察池样本的时间比较（固定09:35承接通过的交集，排除任何时点单一价格K线；不按结果挑股）：', '', '| 时间 | 样本数 | 平均扣费参考 |', '|---|---:|---:|']
            cohort = [x for x in detail if x['in_observation'] and x['gate']=='confirmed' and all(t['reference_net_pct'] is not None and not t['single_price_bar'] for t in x['timing'])]
            for i,(at,_) in enumerate(TIMES):
                mean = sum(x['timing'][i]['reference_net_pct'] for x in cohort)/len(cohort) if cohort else None
                lines.append(f"| {at} | {len(cohort)} | {fmt(mean)} |")
            lines += ['', '09:45/09:50另设当时收盘重新站上开盘价的探索条件，仅保存在JSON；它改变了确认规则，不能拿不同样本直接评选最佳时间。', '']
        summary['days'].append({'date':day,'items':detail,'auction_missing':sum(x['auction_reason']==['竞价排行未覆盖'] for x in obs)})
    lines += ['## 处理结论', '',
              '1. 先补竞价覆盖：已将页面“缺数据”和“规则淘汰”分开，原冻结信号不变。',
              '2. 涨跌停历史接口空响应使入场无法核验；普通主板±10%的公式只能先作为条件参考，仍需确认当时ST/上市/除权等状态，不能直接替代成交证据。',
              '3. 维持主策略规则；将延迟确认作为研究对照，样本不足不宣布最佳买点或持续盈利。',
              '4. 本次只有9月18日具备次交易日完整日线；9月21日与9月22日样本的T+1退出尚未完整到期。', '']
    (ROOT/'rejection_audit_report.md').write_text('\n'.join(lines))
    (ROOT/'rejection_audit_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2))
    print(ROOT/'rejection_audit_report.md')


if __name__=='__main__':
    main()
