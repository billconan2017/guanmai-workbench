"""The new repository only exposes its own API and static frontend."""
import os
import httpx
import pytest
from app.main import app,lifespan

async def test_old_api_routes_are_not_exposed():
    paths={r.path for r in app.routes}
    assert '/api/workbench/execution-desk' in paths
    assert '/api/health' in paths
    assert not any(p.startswith(('/api/trading','/api/scheduler','/api/cockpit')) for p in paths)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
        assert (await c.get('/api/retired-endpoint')).status_code==404

@pytest.mark.skipif(os.environ.get('FUPAN_TEST_DB')!='1',reason='disposable database only')
async def test_standalone_lifespan_and_health():
    from sqlalchemy import text
    from app.database import engine
    try:
        async with lifespan(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
                r=await c.get('/api/health')
                assert r.status_code==200
                assert r.json()['app']=='guanmai-workbench'
    finally:
        # Startup creates a dated account. Do not leak today's account into fixed-date tests.
        async with engine.begin() as c:
            await c.execute(text('DELETE FROM wb_sim_account'))
        await engine.dispose()
