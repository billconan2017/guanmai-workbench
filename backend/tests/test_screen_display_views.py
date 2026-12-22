import json
import pytest
from app.routers import workbench as routes
from app.services import screen_views
from datetime import date


@pytest.fixture
def sample():
    return {'date': '2026-12-11', 'phase': 'live', 'mode': 'short', 'total': 2,
            'market': {'up': 1},
            'rows': [{'code': code, 'pct_chg': pct, 'freshness': {'state': 'fresh', 'label': '两分钟内行情'},
                      'factors': [{'label': '涨幅强度', 'value': pct}], 'quote_api': 'market_snapshot_all'}
                     for code, pct in [('000001', 0), ('600410', 2)]]}


def test_compact_keeps_whole_universe_and_validates_revision(sample):
    first = screen_views.compact_screen(sample, 'table')
    assert len(first['rows']) == 2 and 'factors' not in first['columns']
    assert first['rows'][0][first['columns'].index('pct_chg')] == 0
    assert 'rows' not in screen_views.compact_screen(sample, 'table', first['rows_version'])
    assert 'rows' in screen_views.compact_screen(sample, 'industry', first['rows_version'])
    sample['rows'][0]['freshness']['state'] = 'stale'
    assert 'rows' in screen_views.compact_screen(sample, 'table', first['rows_version'])


async def test_route_contracts(monkeypatch, sample):
    calls = []
    async def build(day, phase, mode, **options):
        calls.append(options)
        if 'only_code' in options:
            return {'rows': [r for r in sample['rows'] if r['code'] == options['only_code']]}
        return sample
    async def summary(day, phase):
        return {'date': day, 'market': sample['market'], 'health': []}
    monkeypatch.setattr(routes.service, 'build', build)
    monkeypatch.setattr(routes.service, 'screen_summary', summary)
    day = date.fromisoformat(sample['date'])
    assert 'rows' not in await routes.screen(day, view='summary')
    assert not calls
    assert await routes.screen(day) is sample
    detail = await routes.screen(day, view='stock', code='600410')
    assert detail['row']['factors'] and detail['row']['code'] == '600410'
    assert calls[-1] == {'only_code': '600410'}
    industry = json.loads((await routes.screen(day, view='industry')).body)
    assert len(industry['rows']) == 2
    assert set(industry['columns']) == {'code','industry','pct_chg','source_at','quote_api'}
