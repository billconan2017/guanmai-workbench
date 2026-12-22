from app.services.period_chart import build_periods

def bar(day,o,c,v=100,sf=0):
    return dict(t=day,o=o,h=max(o,c)+1,l=min(o,c)-1,c=c,pc=o,v=v,a=v*c,sf=sf)


def test_week_native_checked_with_partial_week_and_suspended_day():
    days=['2026-11-30','2026-12-01','2026-12-02','2026-12-03','2026-12-04','2026-12-07','2026-12-08','2026-12-09']
    rows=[bar(day,10,11) for day in days]
    rows[2]=bar(days[2],150,155,0,1)
    weekly=dict(t='2026-12-06',o=10,h=12,l=9,c=11,pc=10,v=400,a=4400)
    result,native,errors=build_periods(rows,[weekly],'week','2026-12-08',days)
    assert len(result)==2 and native==1 and not errors
    assert result[0]['t']==days[4] and result[0]['source']=='native'
    assert result[1]['partial'] and result[1]['sessions']==2 and result[1]['source']=='daily'


def test_inconsistent_provider_falls_back_to_one_daily_revision():
    rows=[bar('2026-01-05',10,11),bar('2026-01-30',11,12),bar('2026-02-02',12,13)]
    native=[dict(t='2026-01-31',o=10,h=80,l=9,c=12,pc=10,v=200,a=2300)]
    items,n,err=build_periods(rows,native,'month','2026-02-02',[r['t'] for r in rows]+['2026-02-03'])
    assert err==1 and not n and all(r['source']=='daily' for r in items)
    assert items[0]['h']==13 and items[-1]['partial']


def test_year_does_not_fill_before_listing_or_after_cutoff_and_flags_gap():
    rows=[bar('2025-07-01',10,11),bar('2025-12-31',11,12),bar('2026-01-05',12,13)]
    items,_,_=build_periods(rows,[],'year','2025-12-31',['2025-01-02','2025-07-01','2025-07-02','2025-12-31'])
    assert len(items)==1 and items[0]['first_trade_date']=='2025-07-01' and items[0]['sessions']==2
    assert '首段' in items[0]['partial_reason'] and '缺口' in items[0]['partial_reason']
