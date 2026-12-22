"""Actual recorded entry events, kept separate from reconstructed outcomes."""
from collections import Counter
from sqlalchemy import text
from app.database import engine


def summarize(signals,events):
    grouped={}
    for e in events:grouped.setdefault(e['signal_id'],[]).append(e)
    items=[]
    for s in signals:
        ev=grouped.get(s['id'],[]);entry=next((e['payload'] for e in ev if e['kind']=='entry'),{});gate=next((e['payload'] for e in ev if e['kind']=='gate'),{})
        ds=[e for e in ev if e['kind'].startswith('diagnostic:')];d=max(ds,key=lambda e:e['created_at'])['payload'] if ds else {}
        confirmed=entry.get('state')=='simulated';result=s.get('result') or {};paths=result.get('paths') or []
        items.append(dict(id=s['id'],day=str(s['trade_date']),code=s['code'],name=s['name'],strategy=s['strategy'],state=entry.get('state') or gate.get('state') or 'pending',confirmed=confirmed,reason=entry.get('reason') or gate.get('reason') or '暂无执行事件',diagnostic=d.get('reason'),paths=paths if confirmed and result.get('execution_origin')=='prospective_confirmed' else [],reconstructed_paths=paths if not confirmed else []))
    reasons=Counter(e['payload'].get('reason','未知') for e in events if e['kind'].startswith('diagnostic:'))
    confirmed=[r for r in items if r['confirmed']];complete=[r for r in confirmed if len(r['paths'])==3 and all(p.get('status')=='evaluated' for p in r['paths'])]
    return dict(items=items,signals=len(items),entry_confirmed=len(confirmed),mature_common=len(complete),days=len({r['day'] for r in items}),first=min((r['day'] for r in items),default=None),last=max((r['day'] for r in items),default=None),states=dict(Counter(r['state'] for r in items)),obstacles=[dict(reason=k,events=v) for k,v in reasons.most_common(5)],verdict='尚无实时确认模拟买入，不能认定策略有效' if not confirmed else '已有模拟入场，仍需共同成熟样本和风险检验',note='每行是一条策略信号，不同策略可能重复同股。只把实时entry事件为simulated的记录算作模拟买入；盘后重建收益单独查看。障碍次数是诊断事件次数，不是股票数。')


async def report():
    async with engine.connect() as c:
        rows=[dict(r) for r in (await c.execute(text('SELECT id,trade_date,code,name,strategy,result FROM wb_paper_signals ORDER BY trade_date DESC,id DESC LIMIT 2000'))).mappings()]
        events=[dict(r) for r in (await c.execute(text('SELECT signal_id,kind,payload,created_at FROM wb_paper_events WHERE signal_id=ANY(:ids)'),{'ids':[r['id'] for r in rows]})).mappings()] if rows else []
    return {**summarize(rows,events),'scope':'最近2000条信号及其执行事件'}
