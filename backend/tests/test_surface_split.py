"""/api/live 与 /api/review 必须真正分开：每个旧端点都有归属，两面交叉调用 404。

兼容层 /api/workbench 仍然保留，但新增路由一律挂在 live 或 review 面上。
"""
import httpx
import pytest

from app.main import app

PREFIX = '/api/workbench'


def _workbench_paths():
    return {
        r.path[len(PREFIX):]
        for r in app.routes
        if getattr(r, 'path', '').startswith(PREFIX)
    }


def _surface_paths(prefix):
    return {
        r.path[len(prefix):]
        for r in app.routes
        if getattr(r, 'path', '').startswith(prefix)
    }


def test_every_workbench_endpoint_has_a_surface():
    wb = _workbench_paths()
    live, review = _surface_paths('/api/live'), _surface_paths('/api/review')
    assert wb, 'workbench 路由为空，测试无意义'
    missing = sorted(wb - live - review)
    assert not missing, '这些端点还没归到实盘或复盘面: ' + ', '.join(missing)


def test_live_surface_excludes_review_endpoints():
    live = _surface_paths('/api/live')
    for name in ('/daily-review', '/lhb-daily', '/limit-diary', '/sector-evolution',
                 '/daily-backfill', '/storage-management', '/readiness'):
        assert name not in live, name


def test_review_surface_excludes_live_endpoints():
    review = _surface_paths('/api/review')
    for name in ('/session', '/market-feed-status', '/market-feed-retry', '/live-quote/{code}',
                 '/intraday/{code}', '/auction-poll', '/five/{code}', '/tick-pulse',
                 '/execution-ledger', '/collect', '/jobs/{job_id}'):
        assert name not in review, name


def test_shared_read_models_exist_on_both_surfaces():
    live, review = _surface_paths('/api/live'), _surface_paths('/api/review')
    for name in ('/screen', '/simulation-account', '/shadow-account', '/chart-period/{code}',
                 '/chart-warm/{code}', '/quote-search', '/mood-snapshot', '/capital-flow',
                 '/market-minute-industries', '/feed-cadence', '/paper-observer',
                 '/auction-review', '/execution-desk', '/market-mood', '/plans', '/terminal-evidence/{code}'):
        assert name in live, name
        assert name in review, name


async def test_plans_exist_with_both_methods_on_both_surfaces():
    for prefix in ('/api/live', '/api/review'):
        pairs = {
            (getattr(r, 'path', ''), m)
            for r in app.routes
            for m in (getattr(r, 'methods', None) or [])
        }
        assert (prefix + '/plans', 'GET') in pairs, prefix
        assert (prefix + '/plans', 'POST') in pairs, prefix


async def test_cross_surface_calls_are_404():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as c:
        assert (await c.get('/api/live/daily-review?day=2026-12-15')).status_code == 404
        assert (await c.get('/api/review/session')).status_code == 404
        assert (await c.get('/api/review/five/000001')).status_code == 404
        assert (await c.get('/api/live/five/000001')).status_code in (200, 404)


async def test_live_screen_rejects_review_phase():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as c:
        r = await c.get('/api/live/screen?phase=review')
    # live 面只接受 pre|live；phase=review 属于复盘面，直接 422，不进业务层
    assert r.status_code == 422


async def test_review_screen_ignores_phase_and_stays_review():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as c:
        r = await c.get('/api/review/screen?phase=live&view=summary&day=2026-12-15')
    assert r.status_code == 200, r.text
    assert r.json()['phase'] == 'review'
