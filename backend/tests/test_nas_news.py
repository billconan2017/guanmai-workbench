from datetime import datetime, timedelta
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import nas_news as nas
from app.youzi import local_panels as lp

NOW = datetime(2026, 12, 22, 14, 0, tzinfo=nas.SH)
DAY = NOW.date().isoformat()
STAMP = NOW.isoformat()
URL = "https://finance.eastmoney.com/a/123.html"
SOURCE = dict(ok=True, name="东方财富", lastSuccess=STAMP, intervalSeconds=60)
ROW = ["123456789012345678", DAY, DAY + " 13:59:00", "媒体", "标题", "", URL]
DATA = dict(date=DAY, sourceStatus=SOURCE, columns=nas.COLUMNS, data=[ROW])


def test_archive_keeps_compatibility_and_provenance(tmp_path, monkeypatch):
    from scripts import disclosure_watch as guard
    monkeypatch.setattr(lp.derive, "DERIVED", tmp_path)
    packet = nas.daily(DATA, NOW, None)
    assert packet["provider"] == "nas_finance"
    assert packet["rows"][0]["id"] == ROW[0]
    lp._write("news", packet, DAY)
    assert guard._load(lp._path("news", DAY), NOW)[1]["provider"] == "nas_finance"
    for bad in [dict(date="2026-12-21"), dict(data=[]), dict(data=[ROW, ROW]),
                dict(sourceStatus=dict(SOURCE, ok=False)),
                dict(sourceStatus=dict(SOURCE, lastSuccess=(NOW-timedelta(minutes=8)).isoformat())),
                dict(data=[ROW[:-1]+["javascript:bad"]]), dict(columns=[])]:
        with pytest.raises(ValueError):
            nas.daily(dict(DATA, **bad), NOW, packet)
    with pytest.raises(ValueError):
        nas.daily(DATA, NOW, dict(rows=[dict(id="4242")]))


def test_remove_unsafe_and_duplicate_links_and_mark_stale():
    item = dict(title="标题", url=URL, summary="private", source="x", publishedAt=STAMP)
    items = [item, item, dict(item, title="2", url="javascript:x")]
    assert nas.articles(items) == [dict(title="标题", url=URL)]
    board = dict(id="b", title="榜", updatedAt=STAMP, status="fresh", items=items)
    assert not nas.boards(dict(boards=[board]), NOW)["boards"][0]["stale"]
    assert nas.boards(dict(boards=[board]), NOW+timedelta(hours=1))["boards"][0]["stale"]
    assert nas.boards(dict(boards=[dict(board, status="error")]), NOW)["boards"][0]["stale"]
    body = nas.finance(dict(sources=dict(x=dict(SOURCE, ok=False)), items=items), NOW)
    assert body["delayed"] and body["items"][0]["stale"] and "private" not in json.dumps(body)


def test_auth_headers_no_redirect_and_shared_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(nas, "STATE", tmp_path)
    monkeypatch.setenv("FINANCE_BASE", "https://finance.example.invalid:6443")
    monkeypatch.setenv("HOT_BASE", "https://boards.example.invalid:6443")
    monkeypatch.setenv("FINANCE_TOKEN", "f-key")
    monkeypatch.setenv("HOT_TOKEN", "h-key")
    calls = []
    def handler(request):
        assert "key" not in str(request.url)
        calls.append(request.headers["X-API-Key"])
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After":"150"})
        return httpx.Response(302, headers={"Location":"https://example.invalid/"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(httpx.HTTPStatusError):
            nas.fetch(c, "FINANCE_TOKEN", "/api_ywjh_news_dc/")
        assert nas.fetch(c, "FINANCE_TOKEN", "/v1/finance") is None
        with pytest.raises(httpx.HTTPStatusError):
            nas.fetch(c, "HOT_TOKEN", "/v1/boards")
        assert calls == ["f-key", "h-key"]


def test_outage_does_not_overwrite_prior_files(tmp_path, monkeypatch):
    monkeypatch.setattr(nas, "ASSETS", tmp_path)
    monkeypatch.setattr(lp.derive, "DERIVED", tmp_path)
    monkeypatch.setattr(nas, "clock", lambda: NOW)
    lp._write("news", nas.daily(DATA, NOW, None), DAY)
    monkeypatch.setattr(nas, "clock", lambda: NOW+timedelta(minutes=6))
    paths = [tmp_path/"nas-finance.json", tmp_path/"nas-boards.json"]
    for path in paths:
        nas.atomic(path, {"previous":True})
    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("timeout")
    monkeypatch.setattr(nas, "fetch", timeout)
    assert nas.main() == 1
    assert all(json.loads(path.read_text()) == {"previous":True} for path in paths)
    assert lp._read("news", DAY)["fetched_at"] == STAMP


@pytest.mark.parametrize("value", ["", "http://bad.invalid", "https://name@bad.invalid", "https://bad.invalid/part", "https://bad.invalid?token=1"])
def test_nas_origin_rejects_non_https_and_embedded_data(monkeypatch, value):
    monkeypatch.setenv("FINANCE_BASE", value)
    with pytest.raises(ValueError):
        nas.base_url("FINANCE_TOKEN")
