"""Exercise the actual bindings without starting schedulers or using the network."""
from unittest.mock import AsyncMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from app.routers.workbench import router
from app.services import sector_evolution, trade_attribution, experiment_lab, terminal_evidence

app = FastAPI()
app.include_router(router)
client = TestClient(app)
DAY = '2025-09-30'
BASE = '/api/workbench/'


@pytest.mark.parametrize('endpoint,service,args,kwargs', [
    ('sector-evolution', sector_evolution, (DAY,), dict(window=10, kind='industry', key=None)),
    ('trade-attribution', trade_attribution, (DAY,), {}),
    ('experiment-lab', experiment_lab, (DAY,), {}),
    ('terminal-evidence/002570', terminal_evidence, ('002570', DAY), {}),
])
def test_read_only_research_routes(endpoint, service, args, kwargs, monkeypatch):
    mock = AsyncMock(return_value={'day':DAY,'status':'partial'})
    monkeypatch.setattr(service, 'report', mock)
    assert client.get(BASE + endpoint).status_code == 422
    assert client.get(BASE + endpoint, params={'day':'2999-01-01'}).status_code == 422
    assert client.post(BASE + endpoint, params={'day':DAY}).status_code == 405
    mock.assert_not_called()
    assert client.get(BASE + endpoint, params={'day':DAY}).json() == mock.return_value
    mock.assert_awaited_once_with(*args, **kwargs)


def test_wrong_kind_window_and_symbols(monkeypatch):
    service = AsyncMock(return_value={})
    monkeypatch.setattr(sector_evolution, 'report', service)
    for extra in ('kind=other','window=1','key='):
        assert client.get(BASE+'sector-evolution?day='+DAY+'&'+extra).status_code == 422
    for code in ('２２２２２２','sse300','1234'):
        assert client.get(BASE+'terminal-evidence/'+code+'?day='+DAY).status_code == 422
    service.assert_not_called()
    assert client.get(BASE+'sector-evolution?day='+DAY+'&kind=concept&key=chgn_25&window=20').status_code == 200
    service.assert_awaited_once_with(DAY, kind='concept', key='chgn_25', window=20)


def test_indices_are_opt_in_and_never_mutate_the_shared_report(monkeypatch):
    from app.services import minute_industries, index_charts
    old = {'day': DAY, 'items': []}
    monkeypatch.setattr(minute_industries, 'report', AsyncMock(return_value=old))
    strip = AsyncMock(return_value=[{'day':DAY, 'code':'399006'}])
    monkeypatch.setattr(index_charts,'index_strip_local',strip)
    path = BASE+'market-minute-industries?day='+DAY
    assert client.get(path).json() == old
    strip.assert_not_called()
    assert client.get(path+'&indices=true').json()['indices'] == strip.return_value
    assert 'indices' not in old
    strip.assert_awaited_once_with(DAY)


def test_diary_requires_real_dates_and_a_supported_window(monkeypatch):
    from app.services import limit_diary
    source = AsyncMock(return_value={'day':DAY,'execution_eligible':False})
    monkeypatch.setattr(limit_diary,'workbench_report',source)
    path=BASE+'limit-diary'
    for params in ({},{'day':'2999-01-01'},{'day':DAY,'window':30}):
        assert client.get(path,params=params).status_code==422
    source.assert_not_called()
    assert client.get(path,params={'day':DAY}).json()==source.return_value
    source.assert_awaited_once_with(DAY,10)
