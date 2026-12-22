from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main


def test_frontend_revalidates_html_and_mutable_assets(tmp_path, monkeypatch):
    (tmp_path / 'index.html').write_text('<html></html>')
    (tmp_path / 'index-a12b_C34.js').write_text('export default 42')
    (tmp_path / 'archive-index.json').write_text('{}')
    monkeypatch.setattr(main, 'DIST', tmp_path)
    server = FastAPI()
    server.mount('/assets', main.FrontendAssets(directory=tmp_path))
    server.add_api_route('/{path:path}', main.web)
    with TestClient(server) as client:
        for path in ['/', '/?page=capital', '/stocks', '/assets/archive-index.json']:
            assert client.get(path).headers['cache-control'] == 'no-cache, must-revalidate'
        asset = '/assets/index-a12b_C34.js'
        response = client.get(asset)
        assert response.headers['cache-control'] == 'public, max-age=31536000, immutable'
        cached = client.get(asset, headers={'if-none-match': response.headers['etag']})
        assert cached.status_code == 304
        assert cached.headers['cache-control'] == response.headers['cache-control']
        assert client.get('/assets/MarketChart-nonexist.js').status_code == 404
