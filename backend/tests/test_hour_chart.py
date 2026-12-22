from datetime import datetime
from app.services import hour_chart as chart
from app.services.data_evidence import SH

DAY='2026-12-08'
def at(hm):return datetime.fromisoformat(DAY+'T'+hm+':00').replace(tzinfo=SH)

def bars(interval=5):
    labels=chart.FIVE if interval==5 else chart.SIXTY
    return [dict(t=DAY+' '+hm+':00',o=10+i,c=10.5+i,l=9+i,h=11+i,v=i+1,a=100*i,pc=9.5+i)
            for i,hm in enumerate(labels)]

def test_sixty_uses_exact_exchange_blocks_and_sums_size():
    end=at('15:00')
    data=chart.read_bars(bars(),[DAY],5,end)
    r=chart.build([DAY],60,end,data,{})
    assert not r['missing_times'] and r['forming'] is None
    assert [b['t'][11:16] for b in r['items']]==list(chart.SIXTY)
    second,third=r['items'][1:3]
    assert second['o']==22 and second['c']==33.5 and third['o']==34 and third['c']==45.5
    assert second['v']==sum(range(13,25))
    assert second['a']==sum(100*i for i in range(12,24))


def test_native_hour_takes_precedence_and_daily_requires_all_four():
    end=at('15:00')
    data=chart.read_bars(bars(60),[DAY],60,end)
    r=chart.build([DAY],240,end,{},data)
    full=r['items'][0]
    assert r['expected_count']==1 and full['v']==10 and full['o']==10 and full['h']==14 and full['c']==13.5
    assert chart.build([DAY],60,end,{},data)['items'][0]['source']=='量脉原生60分钟'
    del data[DAY+' 10:30:00']
    r=chart.build([DAY],240,end,{},data)
    assert not r['items'] and r['missing_times']==[DAY+' 15:00:00'] and r['status']=='missing'


def test_asof_excludes_future_and_shows_ongoing_hour_separately():
    end=at('10:04')
    raw=bars()
    raw.append(dict(raw[0],t=DAY+' 09:35:02',c=10.1))
    five=chart.read_bars(raw,[DAY],5,end)
    sixty=chart.read_bars(bars(60),[DAY],60,end)
    assert len(five)==6 and not sixty
    for interval,scheduled in [(60,'10:30'),(240,'15:00')]:
        r=chart.build([DAY],interval,end,five,sixty)
        assert not r['items'] and not r['missing_times']
        assert r['forming']['v']==21 and not r['forming']['complete']
        assert r['forming']['scheduled_end']==DAY+' '+scheduled+':00'
        assert r['forming']['asof']==DAY+' 10:00:00'
    del five[DAY+' 09:40:00']
    r=chart.build([DAY],60,end,five,sixty)
    assert r['forming'] is None and r['forming_missing_times']==[DAY+' 09:40:00']


def test_no_synthetic_bars_at_lunch_and_no_invented_volume():
    end=at('12:45');raw=bars(60);raw[0]['v']=None
    native=chart.read_bars(raw,[DAY],60,end)
    hourly=chart.build([DAY],60,end,{},native)
    assert len(hourly['items'])==2 and hourly['forming'] is None
    day=chart.build([DAY],240,end,{},native)
    assert day['forming']['asof'].endswith('11:30:00') and day['forming']['v'] is None


async def test_beijing_supplement_uses_bj_endpoint_and_keeps_provenance(monkeypatch):
    from app.services import workbench as wb
    calls=[]
    async def call(api,params,ttl):
        calls.append((api,params['full_code'],params['interval']))
        return dict(ok=True,data=bars(int(params['interval'])))
    async def save(api,day,result):
        assert all(b['source_api']=='market_bj_kline' for b in result['data'])
    monkeypatch.setattr(wb.liangmai,'call',call)
    monkeypatch.setattr(wb,'save_evidence',save)
    for interval in [5,60]:
        output={}
        await chart.supplement('920000',interval,[DAY],at('15:00'),output)
        assert len(output)==(48 if interval==5 else 4)
    assert calls==[('market_bj_kline','920000.BJ','5'),('market_bj_kline','920000.BJ','60')]
    assert chart.kline_market('900901')==('kline_history','900901')


async def test_local_hours_render_and_remote_gaps_share_one_deadline(monkeypatch):
    import asyncio
    from app.services import workbench as wb
    async def days(*args):return [DAY]
    cache=chart.read_bars(bars(),[DAY],5,at('15:00'))
    async def cached(days,code,interval,end):return dict(cache) if interval==5 else {}
    calls=[]
    async def slow(api,params,ttl):
        calls.append(params['interval'])
        await asyncio.sleep(10)
    monkeypatch.setattr(chart,'session_days',days)
    monkeypatch.setattr(chart,'cached',cached)
    monkeypatch.setattr(chart,'REMOTE_BUDGET',.05)
    monkeypatch.setattr(wb.liangmai,'call',slow)
    full=await chart.history_bars('600198',DAY,60)
    assert len(full['items'])==4 and not calls
    del cache[DAY+' 09:35:00']
    partial=await asyncio.wait_for(chart.history_bars('600198',DAY,60),.15)
    assert len(partial['items'])==3 and partial['status']=='partial'
    assert calls==['60']
