"""Regression of price verification under a provider outage. No network, no production writes."""
from datetime import datetime, timedelta
import os
from unittest.mock import AsyncMock

import pytest
from app.services import exit_limits as el, live_inputs as live, paper_account as pa, workbench as wb
from app.services.data_evidence import SH

# Deliberately synthetic quote and inventory. The base exercises half-cent rounding.
DAY = '2026-08-24'
PREV = '2026-08-21'
CODE = '000099'
NOW = datetime(2026, 8, 24, 9, 47, 35, tzinfo=SH)
DAYS = ['2026-08-' + s for s in ('17','18','19','20','21','24')]
Q = dict(code=CODE, t=DAY+' 09:47:20', p=10.51, o=10.20, h=10.60, l=10.10, v=10000, yc=10.45, pc=.57)
CLOSE = dict(day=PREV, price=10.45, session='15:00', bar_at=PREV+' 15:00:00',
             quote_at=PREV+' 15:00:02', checked_at=PREV+' 15:00:10')
BAND = dict(code=CODE, t=DAY, h=11.50, l=9.41, base=10.45)
POS = dict(code=CODE, name='测试样本', id='fixture-1', signal_id=1, buy_day=PREV, price=11.00,
           shares=400, cost=400*11.00+5.04, mark=10.45, mark_at=CLOSE['bar_at'], high_water=11.00)


def context():
    ev = dict(basic_stock_list=dict(status='ready', fetched_at=DAY+' 09:00:00',
                                    payload=[dict(dm=CODE+'.SZ', mc=POS['name'],jys='SZ')]),
              market_snapshot_all=dict(status='ready', fetched_at=DAY+' 09:47:25', payload=[Q.copy()]))
    buy = dict(code=CODE, side='buy', position_id=POS['id'], at=PREV+' 10:15:00',
               evidence=dict(limits=dict(t=PREV, listing_date='2020-01-02')))
    return ev, POS.copy(), [buy], DAYS.copy()


def receipt(**kw):
    return dict(id=1, api='paper_live_limits:'+CODE, status='ready',
                fetched_at=NOW-timedelta(seconds=1), payload=[dict(BAND, **kw)])


def resolve(ctx=None, q=Q, history=(), close=CLOSE, files=()):
    return el.resolve(CODE,DAY,NOW,q,ctx or context(),history,close,files)


def tick(rows,q=Q,pos=POS):
    st=pa.initial(NOW)
    st['rules']['initial_cash']=25000
    st.update(cash=25000-pos['cost'],peak_equity=25000,positions=[pos.copy()])
    return pa.advance(st,NOW,DAYS,[],{CODE:dict(quote=q,limits=rows)},{})


def test_verified_price_bands_never_become_fill_quotes():
    row = resolve()[0]
    assert (row['source'],row['exit_only'],row['h'],row['l']) == ('local_close_snapshot_crosscheck',True,11.50,9.41)
    assert tick([])[1]['decisions'][0]['exit_blocker']=='limits_unavailable'
    state,day=tick([row])
    sale=state['orders'][0]
    assert day['sells']==1 and sale['price']==Q['p'] and sale['reason']=='止损4%'
    assert sale['evidence']['limits']==row
    assert tick([row],pos=dict(POS,buy_day=DAY))[1]['sells']==0
    for q,why in [(dict(Q,p=9.41,l=9.41),'at_lower_limit'),
                  (dict(Q,h=10.51,l=10.51),'single_price'),
                  (dict(Q,t=DAY+' 09:44:00'),'quote_unavailable')]:
        assert tick([row],q)[1]['decisions'][0]['exit_blocker']==why


def test_cache_reuses_band_only_and_has_no_recursion():
    once=resolve()[0]
    ctx=context()
    ctx[0].pop('market_snapshot_all')
    assert not resolve(ctx)
    h=dict(receipt(),status='local',payload=[once],fetched_at=NOW)
    copied=resolve(ctx,history=[h])[0]
    assert copied['receipt_id']==1 and copied['source']=='local_limit_receipt'
    assert not resolve(ctx,history=[dict(h,payload=[copied])])
    assert not resolve(ctx,q=dict(Q,o=10.22),history=[h])
    assert not resolve(ctx,history=[dict(h,payload=[dict(once,snapshot_at=DAY+' 09:10:00')])])
    assert resolve(ctx,history=[receipt()],close=None)[0]['exit_only']


@pytest.mark.parametrize('field,value',[
    ('code','000001'),('dm','000099.SH'),('t',DAY+' 09:45:34'),('t',DAY+' 09:47:36'),
    ('v',0),('sf',1),('yc',10.46),('h',11.51),('l',9.40),('pc',None),('p',10.511)])
def test_no_stale_or_contradictory_held_quote(field,value):
    assert not resolve(q=dict(Q,**{field:value}))


@pytest.mark.parametrize('bad', [
    {'day':DAY},{'bar_at':PREV+' 14:59:00'},{'quote_at':DAY+' 09:30:00'},
    {'checked_at':'2026-08-20 15:00:00'},{'checked_at':DAY+' 10:00:00'},{'price':10.44}])
def test_required_close_chain(bad):
    assert not resolve(close=dict(CLOSE,**bad))


@pytest.mark.parametrize('name',['*ST样本','N样本','XD样本','退样本','S样本','C样本',''])
def test_special_names(name):
    ctx=context()
    ctx[1]['name']=ctx[0]['basic_stock_list']['payload'][0]['mc']=name
    assert not resolve(ctx)


def test_snapshot_security_age_and_listing():
    ctx=context()
    snap=ctx[0]['market_snapshot_all']
    for patch in ({'yc':10.44},{'o':10.22},{'t':DAY+' 09:47:30'},{'t':DAY+' 09:40:00'}):
        snap['payload']=[dict(Q,**patch)]
        assert not resolve(ctx)
    snap['payload']=[Q,Q]
    assert not resolve(ctx)
    ctx=context()
    ctx[2][0]['position_id']='wrong'
    assert not resolve(ctx)
    ctx=context()
    ctx[2][0]['evidence']['limits']['listing_date']=PREV
    assert not resolve(ctx)
    ctx=context()
    ctx[0]['basic_stock_list']['fetched_at']=NOW+timedelta(seconds=1)
    assert not resolve(ctx)
    assert not resolve(close=None)
    ctx=context()
    ctx[0]['stockpool_strong']=dict(status='ready',fetched_at=NOW,payload=[dict(dm=CODE,ztp=11.49)])
    with pytest.raises(el.LimitConflict):resolve(ctx)


def test_receipt_no_lookahead_or_wrong_code():
    ctx=context()
    ctx[0].pop('market_snapshot_all')
    assert resolve(ctx,history=[receipt(t=DAY.replace('-',''))])
    for h in [receipt(t=PREV),receipt(t=DAY+' 14:00:00'),receipt(code='000531'),receipt(dm='000099.SH'),
              dict(receipt(),fetched_at=NOW+timedelta(seconds=1)),receipt(quote_at=DAY+' 13:00:00')]:
        assert not resolve(ctx,history=[h])
    with pytest.raises(el.LimitConflict):resolve(history=[receipt(),receipt(h=11.49)])


def test_dated_local_file(tmp_path,monkeypatch):
    monkeypatch.setenv('GUANMAI_LIMIT_ROOT',str(tmp_path))
    now=datetime.now(SH)
    date=now.strftime('%Y%m%d')
    sub=tmp_path/now.strftime('%Y-%m')
    sub.mkdir()
    f=sub/f'每日涨跌停价格_{date}.csv'
    header='股票代码,交易日期,昨日收盘价,涨停价,跌停价\n'
    body=f'000099.SZ,{date},10.45,11.50,9.41\n'
    for lines,n in [(body,1),(body*2,0),(body.replace('SZ','SH'),0),(body.replace(date,'20200102'),0)]:
        f.write_text(header+lines,encoding='utf-8-sig')
        stamp=datetime.fromtimestamp(f.stat().st_ctime,SH)
        assert len(el.daily_file(CODE,stamp.date().isoformat(),stamp))==n
        assert not el.daily_file(CODE,stamp.date().isoformat(),stamp-timedelta(seconds=1))
    assert resolve(files=[dict(BAND,source='local_daily_file',received_at=NOW)])[0]['exit_only']


@pytest.mark.parametrize('failure',['empty','network','timeout'])
async def test_remote_failure_cannot_disable_local_limits(monkeypatch,failure):
    monkeypatch.setattr(el,'stored',AsyncMock(return_value=([],CLOSE)))
    monkeypatch.setattr(el,'daily_file',lambda *_:[])
    save=AsyncMock()
    monkeypatch.setattr(wb,'save_evidence',save)
    call=AsyncMock(return_value={'ok':False})
    if failure!='empty':call.side_effect=TimeoutError if failure=='timeout' else OSError
    monkeypatch.setattr(wb.liangmai,'call',call)
    rows=await live.limits(CODE,DAY,NOW,Q,held_fallback=True,exit_context=context())
    assert rows and save.await_args.args[2]['_local']
    assert tick(rows)[1]['sells']==1
    call.side_effect=None
    assert not await live.limits(CODE,DAY,NOW,Q)
    assert el.stored.await_count==1


@pytest.mark.parametrize('bad',[[dict(BAND,dm='000099.SH')],[dict(BAND,t=DAY+' 14:00:00')],
                                [dict(BAND,h=11.51)],[BAND,dict(BAND,h=11.51)],[dict(BAND,l=0)]])
async def test_conflicting_remote_limits_do_not_use_fallback(monkeypatch,bad):
    monkeypatch.setattr(el,'lookup',AsyncMock(return_value=resolve()))
    monkeypatch.setattr(wb,'save_evidence',AsyncMock())
    monkeypatch.setattr(wb.liangmai,'call',AsyncMock(return_value=dict(ok=True,data=bad)))
    assert not await live.limits(CODE,DAY,NOW,Q,held_fallback=True,exit_context=context())


async def test_conflict_vs_unavailable(monkeypatch):
    monkeypatch.setattr(wb,'save_evidence',AsyncMock())
    monkeypatch.setattr(wb.liangmai,'call',AsyncMock(return_value=dict(ok=True,data=[BAND])))
    monkeypatch.setattr(el,'lookup',AsyncMock(side_effect=el.LimitConflict))
    assert not await live.limits(CODE,DAY,NOW,Q,held_fallback=True,exit_context=context())
    monkeypatch.setattr(el,'lookup',AsyncMock(side_effect=OSError))
    assert await live.limits(CODE,DAY,NOW,Q,held_fallback=True,exit_context=context())==[BAND]
    monkeypatch.setattr(el,'lookup',AsyncMock(return_value=resolve()))
    assert await live.limits(CODE,DAY,NOW,Q,held_fallback=True,exit_context=context())==[BAND]


def test_preserve_listing_date_for_future_session():
    data=dict(ii=CODE,od='20200102',pk=.01,up=11.50,dp=9.41,pc=10.45,**{'is':0})
    assert live.instrument_limits(data,Q,CODE,DAY,NOW)[0]['listing_date']=='2020-01-02'


async def test_stale_instrument_off_by_one_cent_cannot_supply_missing_limits(monkeypatch):
    data=dict(ii=CODE,pk=.01,up=11.48,dp=9.40,pc=10.44,**{'is':0})
    monkeypatch.setattr(wb.liangmai,'call',AsyncMock(side_effect=[dict(ok=False), dict(ok=True,data=data)]))
    monkeypatch.setattr(wb,'save_evidence',AsyncMock())
    monkeypatch.setattr(wb,'evidence',AsyncMock(return_value={}))
    monkeypatch.setattr(el,'lookup',AsyncMock(return_value=resolve()))
    row,=await live.limits(CODE,DAY,NOW,Q,held_fallback=True,exit_context=context())
    assert row['exit_only'] and row['h']==11.50 and row['l']==9.41


@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1', reason='disposable PostgreSQL only')
async def test_database_does_not_lose_success_on_next_remote_failure(monkeypatch):
    from sqlalchemy import text
    import json
    monkeypatch.setattr(el,'daily_file',lambda *_:[])
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    async with el.engine.connect() as conn:  # leaving the block rolls back the fixtures
        @asynccontextmanager
        async def connection():
            yield conn
        monkeypatch.setattr(el,'engine',SimpleNamespace(connect=connection))
        for shift,status,rows in [(-30,'ready',[BAND]),(-10,'error',[]),(10,'ready',[dict(BAND,l=9)])]:
            await conn.execute(text("""
                INSERT INTO wb_evidence_history(api,trade_date,status,row_count,payload,fetched_at)
                VALUES(:api,:day,:status,:n,CAST(:rows AS jsonb),:ts)
            """),dict(api='paper_live_limits:'+CODE,day=DAY,status=status,n=len(rows),
                      rows=json.dumps(rows),ts=NOW+timedelta(seconds=shift)))
        ctx=context()
        ctx[0].pop('market_snapshot_all')
        band,=await el.lookup(CODE,DAY,NOW,Q,ctx)
        assert band['source']=='local_limit_receipt' and band['exit_only']
        assert band['l']==9.41 and band['received_at']==(NOW-timedelta(seconds=30)).isoformat()
