"""Read-only account diagnostics. Repeated checks are not trades or lost profits."""
from collections import Counter, defaultdict

POST_SETUP_REASONS=('全市场','市场上涨','所属板块','板块与封板','缺少两分钟','当日涨跌停',
                    '涨跌停或单一','当前价偏离','实时涨幅须','持仓或每日','可用资金','同股当日',
                    '账户亏损','已按当前')
DATA_REASONS=('全市场','板块与封板数据','板块数据待','缺少两分钟','当日涨跌停价待','当日高低价缺失')


def summarize(audits):
    groups=defaultdict(list)
    for a in audits:
        if not a.get('day'):continue
        hm=str(a.get('asof',''))[11:16]
        if '09:35'<=hm<a.get('entry_until','10:00'):
            groups[a['day']].append(a)
    out=[]
    for day,rows in sorted(groups.items(),reverse=True):
        candidates=set();triggered=set();blocked=Counter();examples={}
        for a in rows:
            for d in a.get('decisions',[]):
                if 'signal_id' not in d or d.get('window_closed'):continue
                candidates.add(d['code']);reason=d.get('reason','')
                post=d.get('entry_stage') in ('market','sector','quote','limits','price','account') or reason.startswith(POST_SETUP_REASONS)
                if not post:continue
                triggered.add(d['code'])
                if d.get('state') in ('bought','processed'):continue
                blocked[reason]+=1
                examples[reason]={'code':d['code'],'name':d.get('name'), 'at':a['asof']}
        markets=[a.get('market',{}) for a in rows]
        out.append(dict(day=day,rounds=len(rows),candidates=len(candidates),triggered=len(triggered),
                        market_data_rounds=sum(bool(m.get('data_issue')) for m in markets),
                        market_weak_rounds=sum(not m.get('allowed') and not m.get('data_issue') and m.get('active',True) for m in markets),
                        market_pass_rounds=sum(bool(m.get('allowed')) for m in markets),
                        buys=max(a.get('buys',0) for a in rows),
                        blockers=[dict(reason=k,checks=v,kind='data' if k.startswith(DATA_REASONS) else 'strategy',example=examples[k]) for k,v in blocked.most_common()],
                        data_block_checks=sum(v for k,v in blocked.items() if k.startswith(DATA_REASONS))))
    return out


def session_quality(audits):
    """Every recorded market check counts once, independently of entry eligibility."""
    result = []
    for label, start, end in [('早盘','09:35','11:30'), ('午后','13:00','15:00')]:
        rows = sorted((a for a in audits if start <= str(a.get('asof',''))[11:16] < end
                       and a.get('market') and a['market'].get('active',True)), key=lambda a:a['asof'])
        missing = sum(bool(a['market'].get('data_issue')) for a in rows)
        result.append(dict(label=label, rounds=len(rows), insufficient=missing,
                           rate=round(100*missing/len(rows),1) if rows else None,
                           first=rows[0]['asof'] if rows else None,last=rows[-1]['asof'] if rows else None))
    return result
