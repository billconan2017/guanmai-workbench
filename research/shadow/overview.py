"""Private minute-by-minute paper comparison. Uses the isolated books only."""
from pathlib import Path

def publish(root,s,status,key):
    a,b,c=s['first'],s['net'],s['two']
    main=status['production'];receipt=status.get('breadth')
    heading=f"观脉影子账户 · {key[:10]}"
    lines=[f'# {heading}', '',f"上海时间 {status['at'][:19].replace('T',' ')} 更新。主账户只读，以下均为独立模拟。",'']
    if receipt and receipt.get('ok'):
        lines.append(f"09:40 市场宽度为 {receipt['up']:,} / {receipt['n']:,}，上涨占比 {receipt['pct']:.2f}%，{'已过半' if 2*receipt['up']>receipt['n'] else '未过半'}。最早下一交易日使用。")
    else:lines.append('今天尚无通过核验的 09:40 市场宽度。缺少凭证时保持暂停。')
    lines.extend(['',f"主账户权益 {main['equity']:,.2f} 元，持仓 {main['holdings']} 只。独立账户自 {a['started_at'][:19].replace('T',' ')} 开始记录，不补记此前成交。",
        '', '| 模拟路径 | 起点资金 | 当前权益 | 净变化 | 启动后最大回撤 | 成交笔数 | 在仓 |',
        '|---|---:|---:|---:|---:|---:|---|'])
    entries=[('不设峰值暂停',a,'no_peak'),('首胜后回暖',a,'recovery'),('累计盈利后回暖',b,'recovery'),
        ('累计盈利后连续两日回暖',c,'recovery'),('独立一万元',a,'shadow_10000')]
    for label,z,name in entries:
        book=z['books'][name]
        equity=round(book['cash']+sum(p['shares']*p['mark'] for p in book['positions'] if not p.get('closed_at')),2)
        start=10000 if name=='shadow_10000' else z['principal']
        metric=z.setdefault('tracking',{}).setdefault(name,dict(peak=start,mdd=0))
        metric['peak']=max(metric['peak'],equity)
        metric['mdd']=max(metric['mdd'],100*(1-equity/metric['peak']))
        pos='、'.join(p['name'] for p in book['positions'] if not p.get('closed_at')) or '空仓'
        stale=' · 估值待核验' if z['report'].get(name,{}).get('stale_codes') else ''
        lines.append(f"| {label} | {start:,.2f} | {equity:,.2f} | {equity-start:+,.2f} | {metric['mdd']:.2f}% | {len(book['orders'])} | {pos}{stale} |")
    lines+=['','前四条从主账户暂停后的实际可用金额起算。最后一条单独从 1 万元开始。回撤使用启动以来每轮可得估值，费用已扣。所有路径保留 3% 日亏保护。','','## 恢复观察','']
    for label,z,_ in entries[1:4]:
        ob=z['books']['observer']
        net=sum(p['pnl'] for p in ob['positions'] if p.get('closed_at'))
        phase={'watch':'等上一交易日市场回暖' if z['won'] else '等影子账户盈利平仓',
               'resumed':'已允许独立模拟买入','manual_review':'恢复后再次触发，暂停复核'}[z['phase']]
        lines.append(f"- {label}，{phase}。影子观察累计已实现 {net:+,.2f} 元，完整平仓 {sum(bool(p.get('closed_at')) for p in ob['positions'])} 笔。")
    lines+=['','恢复最早在盈利平仓后的下一交易日。市场回暖要求上个交易日 09:40 单批样本至少 4,500 只且上涨严格过半。恢复后若收盘权益尚未收复旧峰值又触发峰值暂停，转人工复核。影子盈亏不计入主账户。']
    if status['issues']:lines+=['','本轮缺口 '+ '、'.join(status['issues'])]
    fills=[(o['at'],label,o) for label,z,name in entries for o in z['books'][name]['orders']]
    if fills:
        lines+=['','## 最近模拟成交','','| 时间 | 路径 | 股票 | 方向 | 股数 | 价格 | 费用 |','|---|---|---|---|---:|---:|---:|']
        for at,label,o in sorted(fills,key=lambda r:r[0],reverse=True)[:12]:
            lines.append(f"| {at[5:19].replace('T',' ')} | {label} | {o['name']} {o['code']} | {'买' if o['side']=='buy' else '卖'} | {o['shares']} | {o['price']:.2f} | {o['fees']:.2f} |")
    return '\n'.join(lines)+'\n'
