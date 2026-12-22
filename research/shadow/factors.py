"""D-1 and D-2 only. Require a complete packet before scoring."""
def measure(k, group, a, b, flow):
    # a and b map codes to (price change %, traded volume); same dated group.
    peers=[c for c in group if c!=k and c in a and c in b and min(a[c][1],b[c][1])>0]
    n=len(peers)
    u=sum(a[c][0]>0 for c in peers)
    v=sum(b[c][0]>0 for c in peers)
    ratio=a[k][1]/b[k][1] if k in a and k in b and min(a[k][1],b[k][1])>0 else None
    net=flow.get(k)
    s=int(2*u>n and u>v) if n>=10 else None
    f=int(net>0) if net is not None else None
    q=int(ratio>=1) if ratio is not None else None
    return dict(peers=n,up1=u,up2=v,net=net,volume_ratio=ratio,S=s,F=f,V=q,
                score=s+f+q if None not in (s,f,q) else None)
def accept(x,rule):
    if not x:return False
    if rule in ('S','F','V'):return x.get(rule)==1
    if x.get('score') is None:return False
    if rule=='双项':return x['score']>=2
    if rule=='三项':return x['score']==3
    if rule=='板块加一':return x['S']==1 and x['score']>=2
    raise ValueError(rule)
