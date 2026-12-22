from decimal import Decimal
from test_datahub import hub, postgres  # reusable disposable database fixtures
from app.services.minute_industries import aggregate


def test_industries_use_median_counted_universe_and_known_cash_only():
    items=aggregate([('000001',-3,Decimal('1.1')),('000002',0,None),('000003',9,Decimal('3.4')),
                     ('000004',None,100),('000005',6,20)],dict.fromkeys(['000001','000002','000003','000004'],'行业'))
    assert items==[dict(name='行业',median_change_pct=0,up=1,count=3,up_pct=33.33,turnover=4.5,amount_count=2)]


def test_only_full_same_day_stock_flow_aggregates_once_and_preserves_true_zero():
    from datetime import datetime
    from app.services.minute_industries import industry_net_flow,SH
    day='2026-12-11';now=datetime(2026,12,11,10,30,tzinfo=SH)
    source='flow_main_inflow_rate_rank'
    def row(code,net,t='2026-12-11T10:25:30+08:00'):
        return dict(code=code,net_inflow=net,source_at=t,source_api=source)
    rows=[row('000001',10),row('000002',-10),row('600001',7),row('600002',None),row('600003',100,'2026-12-10T10:25:30+08:00'),row('999999',100)]
    classes={c:'甲' if c.startswith('0') else '乙' for c in ['000001','000002','600001','600002','600003']}
    body={'day':day,'stock_ranking':{'source_api':source,'complete':True,'row_count':6},'stocks':rows}
    def calculate():return industry_net_flow(day,classes,classes,body,now)
    result=calculate()
    assert result['stocks']==3 and result['universe']==5
    assert result['items']==[dict(name='乙',net_inflow=7,priced=1,members=3),dict(name='甲',net_inflow=0,priced=2,members=2)]
    body['stock_ranking']['complete']=False
    assert calculate() is None
    ranking=body['stock_ranking']
    ranking.update(batch_complete=True,capture='official_audit_sample')
    assert calculate() is None
    ranking.update(capture='gateway',raw_rows=9,duplicate_rows=2,conflict_codes=['000009'])
    subset=calculate()
    assert subset['stocks']==3 and subset['raw_rows']==9 and subset['conflict_count']==1
    ranking['conflict_codes']=['000001']
    assert calculate() is None
    ranking['conflict_codes']=[]
    rows[-1]=rows[0]
    assert calculate() is None


async def test_youzi_industry_net_groups_by_member_codes_not_names(hub, monkeypatch):
    """柚子逐股净额按申万成分股代码归集成行业列（元→亿），无归档返回 None。"""
    import json
    from sqlalchemy import text
    from app.services import minute_industries as mi
    monkeypatch.setattr(mi, 'engine', hub)
    day = '2026-12-18'
    payload = {'source_date': day, 'rows': [
        {'code': '000001', 'main': 1.5e8}, {'code': '000002', 'main': -0.5e8},
        {'code': '600001', 'main': 2e8}, {'code': '600002', 'main': None},
        {'code': '999999', 'main': 9e9},          # 不在成分股表 → 不计
        {'code': '000003', 'main': 'bad'},        # 非数值 → 不计
    ]}
    async with hub.begin() as conn:
        await conn.execute(text("""INSERT INTO wb_evidence (api,trade_date,payload,status)
            VALUES ('youzi_fund_daily',:day,CAST(:p AS jsonb),'ready')"""),
            dict(day=day, p=json.dumps(payload)))
    industries = {'000001': '银行', '000002': '银行', '000003': '银行', '600001': '证券', '600002': '证券'}
    out = await mi.youzi_industry_net(day, industries)
    assert out['unit'] == '亿' and out['source'] == 'youzi_fund_daily' and out['source_date'] == day
    items = {i['name']: i for i in out['items']}
    assert items['银行'] == dict(name='银行', net_inflow=1.0, priced=2)
    assert items['证券'] == dict(name='证券', net_inflow=2.0, priced=1)
    # 历史日无归档：None，不伪造
    assert await mi.youzi_industry_net('2026-12-17', industries) is None
