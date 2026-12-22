from app.services.evolved_research import assess,select

def features(**kw):
 return dict(gate='confirmed',gap=1,body_pct=1,chase=.2,close_location=.8,market_ratio=1.1,sector_count=4,sector_delta=1,trend_ok=True,bias=10,theme='科技',positive_lhb=True,**kw)

def test_risk_gates_and_ablations():
 f=features()
 assert assess(f)['eligible']
 assert not assess({**f,'chase':2})['eligible']
 assert not assess({**f,'market_ratio':None})['eligible']
 assert assess({**f,'market_ratio':None},'entry_only')['eligible']
 assert not assess({**f,'trend_ok':None})['eligible']
 assert assess({**f,'trend_ok':None},'context')['eligible']

def test_selection_ignores_outcomes_capacity_and_cooldown():
 cal=['2025-01-'+str(i).zfill(2) for i in range(1,11)]
 rows=[{'day':cal[0],'code':str(i),'features':{**features(),'theme':'科技' if i<3 else '制造'},'future':i} for i in range(5)]
 rows.append({'day':cal[1],'code':'0','features':features(),'future':100})
 a=select(rows,'complete',cal)
 assert len(a)==3 and len({x['code'] for x in a})==3
 for r in rows:r['future']=-999
 b=select(rows,'complete',cal)
 assert [(r['day'],r['code']) for r in a]==[(r['day'],r['code']) for r in b]
 assert sum(r['features']['theme']=='科技' for r in a)<=2
