"""Independent, read-only collection audit; no production import."""
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import sqlite3,json,os
base=Path.home()/'.local/share/guanmai/research'
root=base/'recovery-v2'
now=datetime.now(ZoneInfo('Asia/Shanghai'))
date=str(now.date())
def get(i):
    path=base/f'recovery-v{i}/trial.sqlite3'
    db=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=3)
    try:
        result={}
        for key,v in db.execute('SELECT k,v FROM ticks WHERE k LIKE ? ORDER BY k',(date+'%',)):
            # The second 09:40 tick is a breadth check. Preserve the first tick's actual quotes.
            tick=json.loads(v)
            row=result.setdefault(key[:16],tick)
            if tick is not row:
                status=tick['status']
                if status.get('breadth'):row['status']['breadth']=status['breadth']
                row['status'].setdefault('issues',[]).extend(status.get('issues',[]))
        return result
    finally:db.close()

def signals(tick,minute):
    result={}
    for lane,books in tick.get('records',{}).items():
        for book,r in books.items():
            if r.get('day')!=minute[:10]:continue
            for d in r.get('decisions',[]):
                if d.get('signal_id') is None:continue
                key=(str(d.get('code')),str(d['signal_id']))
                result.setdefault(key,{})[lane+'/'+book]={k:d.get(k) for k in ('state','reason','window_closed','at')}
    return result

def compare(old,new):
    output=[]
    for minute in sorted(old.keys()|new.keys()):
        if not '09:30'<=minute[11:]<'11:30':continue
        a,b=old.get(minute,{}),new.get(minute,{})
        x,y=signals(a,minute),signals(b,minute)
        left,right=a.get('quotes',{}),b.get('quotes',{})
        quotes=[]
        for code in sorted(left.keys()|right.keys()):
            def receipt(data):
                if code not in data:return None
                packet=data[code]
                q=packet.get('quote') or {}
                return dict(price=q.get('p'),time=q.get('t'),received=packet.get('quote_received_at'),
                            issue=(packet.get('entry_validation') or {}).get('issue'))
            u,v=receipt(left),receipt(right)
            pair=bool(u and v and u['price'] is not None and v['price'] is not None)
            quotes.append(dict(code=code,original=u,trial=v,paired=pair,
                               different=pair and str(u['price'])!=str(v['price'])))
        output.append(dict(minute=minute,original=bool(a),trial=bool(b),quotes=quotes,
            decisions=[dict(code=k[0],signal_id=k[1],original=x.get(k),trial=y.get(k)) for k in sorted(x.keys()|y.keys())]))
    return output

def report():
    old,new=get(1),get(2)
    details=compare(old,new)
    a,b=({k:t['status'] for k,t in d.items()} for d in (old,new))
    quotes=[q for row in details for q in row['quotes']]
    signals_seen=[x for row in details for x in row['decisions']]
    factor_count=next((r['input']['count'] for r in reversed(list(b.values())) if 'count' in (r.get('input') or {})), '无有效记录')
    both=sorted(a.keys()&b.keys())
    paired=[k for k in both if '09:30'<=k[11:]<'11:30']
    errors=[k for k in both if a[k].get('issues') or b[k].get('issues')]
    same=sum(a[k].get('candidates')==b[k].get('candidates') for k in paired)
    latest=b[max(b)] if b else {}
    v1=a[max(a)] if a else {}
    rows=['# 恢复试验同步检查',now.isoformat(),'',
          f'原影子 {len(a)} 分钟，新影子 {len(b)} 分钟。早盘共同记录 {len(paired)} 分钟，候选数量相同 {same} 分钟。相同数量不证明相同报价或成交。',
          f'仅原影子 {len(a.keys()-b.keys())} 分钟，仅新影子 {len(b.keys()-a.keys())} 分钟。09:40 多次核验按分钟去重，09:29 仅新组预检。共同记录中报告数据问题 {len(errors)} 分钟。',
          '最近时间 '+str(max(a,default='缺原记录'))+' / '+str(max(b,default='缺新记录')),
          '预检 '+('已写入' if (root/(date+'-preflight.json')).exists() else '未找到，请检查预检任务'),
          '新组完整因子数量 '+str(factor_count),
          '当日 09:40 广度 '+str((latest.get('breadth') or {}).get('pct','暂无')),
          '原影子累计恢复组权益 '+str(v1.get('books',{}).get('cumulative_recovery',{}).get('equity','暂无')),'',
          '|独立组|状态|试验权益|观察权益|累计订单|持仓|','|---|---|---:|---:|---:|---|']
    for k,z in latest.get('books',{}).items():
        rows.append('|'+ '|'.join(map(str,[k,z['phase'],z['equity'],z['observer'] if k!='独立观测' else '—',z['orders'],','.join(z['holdings']) or '空仓']))+'|')
    if not paired:rows.append('未见共同早盘记录，不能判为通过。')
    rows+=['','异常分钟（最多20条）']+[str((k,a[k].get('issues'),b[k].get('issues'))) for k in errors[:20]]
    rows+=['','## 早盘逐分钟核对','',
        f"报价涉及 {len(quotes)} 条分钟与代码组合，双方有价 {sum(x['paired'] for x in quotes)} 条，其中报价值不同 {sum(x['different'] for x in quotes)} 条。",
        f"按分钟、证券代码与信号 ID 对齐决策记录 {len(signals_seen)} 条，双方均有记录 {sum(bool(x['original'] and x['trial']) for x in signals_seen)} 条。",
        '附表逐分钟记录报价、报价时刻、收到时刻、准入问题和各账本决策。重复报告的决策与关闭窗口均可能出现。计数不代表成交笔数，缺记录也可能是组别规则所致。']
    return '\n'.join(rows),details
if __name__=='__main__':
    os.umask(0o077)
    data,details=report()
    target=root/(date+'-'+now.strftime('%H%M')+'-同步检查.md')
    sidecar=target.with_suffix('.json')
    sidecar.write_text(json.dumps(details,ensure_ascii=False,indent=2))
    target.write_text(data+'\n\n附表 '+sidecar.name+'\n')
    print(target)
