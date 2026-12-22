"""Research-only entry filters; never override execution permission."""
from app.services.recent_replay import confirmation_gate,valid_bar
FILTERS={'baseline':'原承接条件','close70':'收盘位于首根振幅上方30%','auction5':'竞价涨幅不超过5%','surge3':'首根上涨不超过3%'}

def features(day,minute,auction_pct):
    b=next((b for b in minute if b.get('t')==day+' 09:35:00'),None)
    gate=confirmation_gate(day,minute)
    if not b or not valid_bar(b):return {'gate':gate['state'],'reason':gate['reason']}
    span=b['h']-b['l']
    return {'gate':gate['state'],'reason':gate['reason'],'open':b['o'],'close':b['c'],
      'body_pct':round((b['c']/b['o']-1)*100,4),'close_location':round((b['c']-b['l'])/span,4) if span>0 else None,'auction_pct':auction_pct}

def accepts(f,rule):
    if f['gate']!='confirmed':return False
    if rule=='baseline':return True
    if rule=='close70':return f.get('close_location') is not None and f['close_location']>=.7
    if rule=='auction5':return isinstance(f.get('auction_pct'),(int,float)) and f['auction_pct']<=5
    if rule=='surge3':return f.get('body_pct') is not None and f['body_pct']<=3
    raise ValueError(rule)
