from datetime import datetime
import pytest
from app.services import live_inputs, workbench
from app.services.data_evidence import SH

DAY = '2026-12-03'
NOW = datetime(2026,12,3,10,30,tzinfo=SH)
IDENTITY = {'name':'冰山冷热','listing':'1993-12-08'}
QUOTE = dict(code='000530',o=13.78,p=14.34,h=14.89,l=13,yc=13.64,v=100,pc=5.13,t=NOW.isoformat())


def public_record(change=None):
    fields = ['']*49
    values = {0:'51',1:'冰山冷热',2:'000530',3:'14.34',4:'13.64',5:'13.78',6:'2191986',
              30:'20261203102930',33:'14.89',34:'13.00',47:'15.00',48:'12.28'}
    values.update(change or {})
    for index,value in values.items():
        fields[index] = value
    return 'v_sz000530="' + '~'.join(fields) + '";'


def checked(raw, quote=QUOTE):
    return live_inputs.held_public_limits(raw,IDENTITY,quote,'000530',DAY,NOW)


def test_separately_sourced_limits_for_exit_only():
    result = checked(public_record())[0]
    assert (result['h'],result['l'],result['exit_only']) == (15,12.28,True)
    assert result['public_at'] != result['quote_at']


@pytest.mark.parametrize('change',[{1:'错误简称'}, {2:'000531'}, {3:'NaN'}, {4:'14.38'}, {5:'13.77'},
    {6:'0'},{30:'bad date'}, {30:'20261203103100'}, {30:'20261202103000'}, {30:'20261203102759'},
    {33:'13.12'}, {34:'12.25'}, {47:'15.01'}, {48:'12.29'}])
def test_mismatch_blocks_exit_evidence(change):
    assert not checked(public_record(change))


def test_fails_closed_for_malformed_or_mismatched_local_data():
    assert not checked('')
    assert not checked(public_record().replace('v_sz','v_sh'))
    assert not checked(public_record(),dict(QUOTE,code='000531'))
    assert not checked(public_record(),dict(QUOTE,t='2026-12-03 10:27:59'))


async def test_network_eligibility_and_limit_conflict(monkeypatch):
    called=[]
    raw = public_record()
    async def public(code):
        called.append(code)
        return raw
    async def call(api,params,ttl):
        if api=='basic_stock_instrument':
            return dict(ok=True,data=dict(ii='000530',name='冰山冷热',od='1993-12-08',pk=.01,
                                          pc=14.38,up=15.82,dp=12.94,**{'is':0}))
        return dict(ok=True,data=[])
    async def save(*args):pass
    ev = {'basic_stock_list':dict(status='ready',fetched_at=NOW,payload=[dict(dm='000530.SZ',mc='冰山冷热')]),
          'basic_trade_calendar':dict(payload=['20261126','20261127','20261130','20261201','20261202','20261203'])}
    async def evidence(day):return ev
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW
    monkeypatch.setattr(live_inputs,'datetime',Clock)
    monkeypatch.setattr(live_inputs,'public_limit_quote',public)
    monkeypatch.setattr(workbench,'save_evidence',save)
    monkeypatch.setattr(workbench,'evidence',evidence)
    monkeypatch.setattr(workbench.liangmai,'call',call)
    assert not await live_inputs.limits('000530',DAY,NOW,QUOTE)
    ev['stockpool_strong']=dict(status='ready',fetched_at=NOW,payload=[dict(dm='000530',ztp=15.25)])
    assert not await live_inputs.limits('000530',DAY,NOW,QUOTE,held_fallback=True)
    assert not called
    del ev['stockpool_strong']
    assert (await live_inputs.limits('000530',DAY,NOW,QUOTE,held_fallback=True))[0]['exit_only']
    assert called==['000530']


@pytest.mark.parametrize('failure',['timeout','bad_encoding','success'])
async def test_public_quote_minimises_requests_and_fails_closed(monkeypatch,failure):
    calls=[]
    class Response:
        content=b'\xff' if failure=='bad_encoding' else public_record().encode('gb18030')
        def raise_for_status(self):pass
    class Client:
        def __init__(self,**kwargs):
            assert kwargs['trust_env'] is False and kwargs['follow_redirects'] is False
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get(self,url):
            calls.append(url)
            if failure=='timeout':raise live_inputs.httpx.ReadTimeout('timeout')
            return Response()
    monkeypatch.setattr(live_inputs.httpx,'AsyncClient',Client)
    monkeypatch.setattr(live_inputs,'_public_cache',live_inputs.OrderedDict())
    assert not await live_inputs.public_limit_quote('000530&other')
    first=await live_inputs.public_limit_quote('000530')
    assert first==await live_inputs.public_limit_quote('000530')
    assert bool(first)==(failure=='success')
    assert calls==['https://qt.gtimg.cn/q=sz000530']
