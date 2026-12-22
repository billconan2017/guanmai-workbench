"""Exploratory T+1 exit references. No live policy mutation or orders."""
from decimal import Decimal, ROUND_HALF_UP
from app.liangmai.parsing import number, source_date
from app.services.recent_replay import valid_bar, POLICY

HOLDS=(1,2,3,5)
POLICIES=[{'id':f'close_{h}','hold':h,'target':None,'stop':None} for h in HOLDS]+[
    {'id':f'h{h}_tp{tp}_sl3','hold':h,'target':tp,'stop':3} for h in HOLDS for tp in (None,3,5,8)]

def money(entry,exit_price):
    n=int(POLICY['budget_per_trade']/entry/100)*100
    def cost(n):
        gross=n*entry
        return gross+max(5,gross*.0003)+gross*.00101
    while n and cost(n)>POLICY['budget_per_trade']:n-=100
    if not n:return None
    gross=n*exit_price;proceeds=gross-max(5,gross*.0003)-gross*.00151
    return {'shares':n,'net_pct':round((proceeds/cost(n)-1)*100,3),'pnl':round(proceeds-cost(n),2)}

def ticks(price,percent):
    return float((Decimal(str(price))*(1+Decimal(str(percent))/100)).quantize(Decimal('.01'),rounding=ROUND_HALF_UP))

def evaluate_exit(day,entry,calendar,daily,minutes,limits,asof,policy):
    future=sorted({source_date(d) for d in calendar if source_date(d) and source_date(d)>day})
    if len(future)<policy['hold']:
        return {'status':'pending','reason':'退出窗口尚未完整到期'}
    deadline=future[policy['hold']-1];days=[d for d in future[:policy['hold']] if d<=asof];ds={source_date(b.get('t')):b for b in daily};stops={source_date(b.get('t')):b for b in limits}
    if not money(entry,entry):return {'status':'unaffordable','reason':'1万元不足100股及费用'}
    if not ds.get(day) or not valid_bar(ds[day]):return {'status':'unknown','reason':'买入日日线缺失或无效'}
    target=ticks(entry,policy['target']) if policy['target'] is not None else None
    stop=ticks(entry,-policy['stop']) if policy['stop'] is not None else None
    expected={f'{h:02}:{m:02}' for h in range(9,16) for m in range(0,60,5) if '09:35'<=f'{h:02}:{m:02}'<='11:30' or '13:05'<=f'{h:02}:{m:02}'<='15:00'}
    def finish(d,t,price,reason,bar,ambiguous=False,optimistic=None):
        floor=number(stops.get(d,{}).get('l'))
        if number(bar.get('h'))==number(bar.get('l')) or floor is not None and price<=floor:
            return {'status':'blocked','reason':'单价K线或卖出触及跌停，不能假定成交','date':d,'time':t}
        value=money(entry,price)
        return {'status':'reference','exit_date':d,'exit_time':t,'exit_price':price,'reason':reason,**value,
                'ambiguous':ambiguous,'optimistic_net_pct':money(entry,optimistic)['net_pct'] if optimistic else None,
                'limit_data_present':floor is not None,'execution_verified':False}
    previous=day
    for d in days:
        b=ds.get(d)
        if not b or not valid_bar(b):return {'status':'unknown','reason':'日线缺失、停牌或无效'}
        if number(b.get('pc')) is None or abs(number(b['pc'])-number(ds[previous]['c']))>.015:
            return {'status':'unknown','reason':'前收不连续，不能跨除权直接比较'}
        previous=d
        if target is None and stop is None:
            if d==deadline:return finish(d,'15:00',ds[d]['c'],'固定交易日收盘参考',ds[d])
            continue
        bars={str(b.get('t'))[11:16]:b for b in minutes if source_date(b.get('t'))==d and valid_bar(b)}
        if set(bars)!=expected:return {'status':'unknown','reason':'完整交易日5分钟线不足48根，不能跳过缺口触价'}
        for hm,b in sorted(bars.items()):
            op=number(b['o']);hi=number(b['h']);lo=number(b['l'])
            if stop is not None and op<=stop:return finish(d,hm,op,'跳空低于止损，按开盘参考而非止损价',b)
            # Resting target limit: conservatively retain the target, not a better opening price.
            if target is not None and op>=target:return finish(d,hm,target,'开盘超过止盈阈值，仅取阈值参考',b)
            hit_stop=stop is not None and lo<=stop;hit_target=target is not None and hi>=target
            if hit_stop:return finish(d,hm,stop,'同根先后不明，止损优先' if hit_target else '触及止损参考',b,hit_target,target if hit_target else None)
            if hit_target:return finish(d,hm,target,'触及止盈参考',b)
        if d==deadline:return finish(d,'15:00',ds[d]['c'],'未触发阈值，持有上限收盘参考',bars['15:00'])

    return {'status':'pending','reason':'退出窗口尚未完整到期，已完成交易日尚未触发'}


def report():
    import json
    from pathlib import Path
    path=Path(__file__).resolve().parents[3]/'data/research/exit_study.json'
    if not path.exists():return {'complete':False,'summary':[],'samples':[],'policies':POLICIES}
    data=json.loads(path.read_text())
    return {**data,'samples':[{k:v for k,v in sample.items() if k not in ('daily','minutes','limits')} for sample in data.get('samples',[])]}
