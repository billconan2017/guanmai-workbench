"""Standalone nightly job against the same local PostgreSQL cluster as deploy/serve.py."""
import asyncio
import os
from pathlib import Path


def configure_database():
    # app.database builds its engine at import time. Configure the socket first.
    state = Path(os.environ.get('GUANMAI_STATE') or Path.home()/'.local/share/guanmai/postgres')
    os.environ.setdefault('PG_HOST', str(state/'socket'))
    os.environ.setdefault('PG_PORT', '55440')
    os.environ.setdefault('PG_DATABASE', 'postgres')


async def main():
    configure_database()
    from app.database import engine
    from app.datahub.inventory import publish_snapshot, snapshot_path

    try:
        report = await publish_snapshot()
        print(f"{report['checked_at']} {len(report['datasets'])} datasets -> {snapshot_path()}", flush=True)
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
