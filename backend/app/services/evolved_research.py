"""A frozen research hypothesis: hot-sector, moderate entry, prior trend. No orders."""
VERSION='hot-pullback-confirm-v1'

def assess(f,variant='complete'):
    reasons=[]
    if f.get('gate')!='confirmed':reasons.append('首5分钟未收阳')
    if f.get('gap') is None or not -2<=f['gap']<=4:reasons.append('开盘跳空不在−2%至4%')
    if not .2<=f.get('body_pct',-999)<=2.5:reasons.append('首5分钟涨幅不在0.2%至2.5%')
    if f.get('chase') is None or not -1<=f['chase']<=1:reasons.append('参考买价偏离首5分钟收盘超过1%')
    if f.get('close_location') is None or f['close_location']<.5:reasons.append('首5分钟承接偏弱')
    if variant!='entry_only':
        if f.get('market_ratio') is None or f['market_ratio']<.8:reasons.append('前晚涨停家数收缩超过20%或缺失')
        if f.get('sector_count',0)<3 or f.get('sector_delta') is None or f['sector_delta']<0:reasons.append('题材涨停不足3只或未延续')
    if variant=='complete':
        if not f.get('trend_ok'):reasons.append('信号日前20日均线未上行或数据不足')
        if f.get('bias') is None or not 0<=f['bias']<=20:reasons.append('偏离20日均线过大')
    score=round(min(f.get('sector_count',0),6)*5+min(max(f.get('sector_delta') or 0,0),4)*5+(15 if f.get('trend_ok') else 0)+min(f.get('close_location') or 0,1)*20+(10 if f.get('positive_lhb') else 0)+max(0,5-abs(f.get('gap') or 0)),3)
    return {'eligible':not reasons,'reasons':reasons,'score':score}

def select(rows,variant,calendar):
    # Fixed capacity and cooldown use only candidate-time features, never future results.
    from collections import defaultdict
    groups=defaultdict(list)
    for r in rows:
        a=assess(r['features'],variant)
        if a['eligible']:groups[r['day']].append({**r,'score':a['score']})
    picked=[];last={};ix={d:i for i,d in enumerate(calendar)}
    for day,rs in sorted(groups.items()):
        sectors={};n=0
        for r in sorted(rs,key=lambda r:(-r['score'],r['code'])):
            if r['code'] in last and ix[day]-last[r['code']]<=5:continue
            theme=r['features'].get('theme') or '未知'
            if sectors.get(theme,0)>=2 or n>=3:continue
            picked.append(r);last[r['code']]=ix[day];sectors[theme]=sectors.get(theme,0)+1;n+=1
    return picked
