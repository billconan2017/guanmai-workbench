"""Keep disposable PostgreSQL connections on the event loop of their test."""
import os
import pytest
import pytest_asyncio


@pytest.fixture(autouse=True)
def _isolated_ths_taxonomy(monkeypatch, tmp_path):
    """Synthetic tests must never read the production THS reference snapshot.

    Tests that exercise the taxonomy override THS_TAXONOMY_PATH themselves;
    the loader is mtime-aware, so re-pointing the env var is enough.
    """
    monkeypatch.setenv('THS_TAXONOMY_PATH', str(tmp_path / 'absent-ths-taxonomy.json'))
    from app.services import ths_taxonomy
    ths_taxonomy.reset()
    yield
    ths_taxonomy.reset()


@pytest_asyncio.fixture(autouse=os.getenv('FUPAN_TEST_DB') == '1')
async def release_test_connections():
    # The production process has one loop. pytest creates a new one per test.
    # Returning an asyncpg connection to a pool across loops is invalid.
    from app.database import engine
    yield
    await engine.dispose()

@pytest.fixture(autouse=True)
def _isolated_guanmai_state(monkeypatch, tmp_path):
    """Host-local state (queue lock, health receipts, budget meter) must never
    collide with the live service while the suite runs."""
    monkeypatch.setenv('GUANMAI_STATE', str(tmp_path / 'guanmai-state'))

    # A review test with mocked empty evidence must never publish over a real session.
    from app.services import derive
    monkeypatch.setattr(derive, "WAREHOUSE", tmp_path / "v9" / "chart_bars")
    monkeypatch.setattr(derive, "DERIVED", tmp_path / "v9" / "derived")
    monkeypatch.setenv('GUANMAI_MERGE_ROOT', str(tmp_path / 'v9' / 'derived'))
    monkeypatch.setenv('GUANMAI_CLASSIFY_ROOT', str(tmp_path / 'v9' / 'derived'))
