"""Guanmai workbench with a local chart producer and a separate simulated trading ledger."""
from contextlib import asynccontextmanager
from pathlib import Path
import re
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from app.database import engine
from app.cache import cache
from app.liangmai.client import liangmai
from app.routers.workbench import router
from app.routers.chart_feed import router as feed_router
from app.routers.minute_watch import router as minute_watch_router
from app.routers.live import router as live_router
from app.routers.review import router as review_router
from app.routers.youzi import router as youzi_router, review_router as youzi_review_router
from app.chart_feed import collector
from app.services.workbench import recover_jobs

@asynccontextmanager
async def lifespan(app):
    async with engine.connect() as conn:
        await conn.execute(text('SELECT 1'))
    await recover_jobs()
    await cache.connect()
    await liangmai.connect()
    from app.services.paper_account import initialize, enable_dynamic
    await initialize()
    await enable_dynamic()
    # Index reconciled historical JSON fills into the (possibly empty) ledger.
    # Read-only towards history: only passes when the cash chain self-check holds.
    from app.services.order_ledger import backfill_verified_history
    await backfill_verified_history()
    from app.services import viewed_quote
    viewed_quote.start()
    from app.chart_feed.period_cache import prepare_local_charts
    from app.chart_feed.market_snapshots import prepare_coverage
    await prepare_local_charts()
    await prepare_coverage()
    from app.services.market_minute_store import resume_receipts
    resume_receipts()
    collector.start()
    from app.services.terminal_evidence import warm_index_strip
    warm_index_strip()
    from app.shadow import runner
    runner.start()
    try:
        yield
    finally:
        from app.services import market_feed
        from app.services import auction_poll
        from app.chart_feed.period_cache import close_cache
        await runner.stop()
        await collector.stop()
        await close_cache()
        await viewed_quote.stop()
        await auction_poll.stop()
        await market_feed.stop()
        await liangmai.close()
        from app.youzi.client import youzi
        await youzi.close()
        await cache.disconnect()
        await engine.dispose()

app=FastAPI(title='观脉 Guanmai Workbench',version='1.0.0',lifespan=lifespan)
app.include_router(router)
app.include_router(feed_router)
app.include_router(minute_watch_router)
app.include_router(live_router)
app.include_router(review_router)
app.include_router(youzi_router)
app.include_router(youzi_review_router)

@app.get('/api/health')
async def health():
    async with engine.connect() as conn:
        await conn.execute(text('SELECT 1'))
    return {'status':'ok','app':'guanmai-workbench','version':'1.0.0'}

DIST=Path(__file__).resolve().parents[2]/'frontend'/'dist'
REVALIDATE = 'no-cache, must-revalidate'
HASHED_ASSET = re.compile(r'-[A-Za-z0-9_-]{8}\.(?:js|css)$')


class FrontendAssets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers['Cache-Control'] = (
            'public, max-age=31536000, immutable' if HASHED_ASSET.search(path) else REVALIDATE
        )
        return response


if (DIST/'assets').is_dir():
    app.mount('/assets',FrontendAssets(directory=DIST/'assets'),name='assets')

@app.get('/{path:path}',include_in_schema=False)
async def web(path:str):
    if path.startswith('api/') or path=='api':raise HTTPException(404,'Not Found')
    if not (DIST/'index.html').is_file():raise HTTPException(503,'Build frontend with npm run build')
    return FileResponse(DIST/'index.html', headers={'Cache-Control': REVALIDATE})
