"""No credentials, API, production warehouse or strategy engine used."""
import hashlib
import io
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.adapters import fuyao_dump as net
from app.services import fuyao_daily as service


def _bar(day, price=2.0, symbol="000001.SZ"):
    return dict(thscode=symbol, currency="CNY", interval="1d", adjusted="none",
                date_ms=service._ms(f"2024-05-{day:02d}"), open_price=1.0, close_price=price,
                low_price=1.0, high_price=3.0, volume=159.0, turnover=310.40)


def _action(day, cash):
    return dict(thscode="000001.SZ", ticker="000001", ex_date_ms=service._ms(f"2024-05-{day:02d}"),
                dividend_per_share=cash, per_share_bonus=0., allotment_ratio=0.,
                allotment_price=0., currency="CNY")


@pytest.fixture
def dumps(tmp_path, monkeypatch):
    monkeypatch.setenv("GUANMAI_FUYAO_DAILY_ROOT", str(tmp_path))
    monkeypatch.setattr(service, "_MIN_BASE", (2, 1))
    monkeypatch.setattr(service, "_MIN_RECENT", 2)
    rows = {service.BASE: [_bar(6), _bar(7), _bar(6, symbol="920097.BJ")],
            service.RECENT: [_bar(7), _bar(8)],
            service.EVENTS: [_action(6, .1), _action(6, .1), _action(7, .1),
                             _action(7, .2), _action(9, .3)]}
    calls = []

    def fetch(kind, folder):
        calls.append(kind)
        folder.mkdir(exist_ok=True)
        buf = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(rows[kind]), buf)
        digest = hashlib.sha256(buf.getvalue()).hexdigest()
        file = f"{kind}-{digest}.parquet"
        (folder / file).write_bytes(buf.getvalue())
        return dict(sha256=digest, file=file, bytes=len(buf.getvalue()))

    monkeypatch.setattr(service, "download", fetch)
    return rows, calls


def test_full_recent_and_actions_are_separate_and_idempotent(dumps):
    rows, calls = dumps
    assert service.status()["status"] == "missing"
    assert service.history("000001")["items"] == []
    result = service.refresh("2024-05-08", full=True)
    assert result["rows"] == 4 and result["days"] == 3 and result["codes"] == 2
    increments = result["datasets"][service.RECENT]
    assert increments["added"] == 1 and increments["corrected"] == 0
    events = result["datasets"][service.EVENTS]
    assert events["effective_rows"] == 1 and events["identical_duplicates"] == 1
    assert events["conflict_rows"] == 2 and events["pending_events"] == 1
    assert events["conflicts"] == [{"thscode": "000001.SZ", "day": "2024-05-07"}]
    assert not service.refresh("2024-05-08", full=True)["changed"]
    h = service.history("000001.SZ")
    assert h["adjustment"] == "n"
    assert [item["t"] for item in h["items"]] == ["2024-05-06", "2024-05-07", "2024-05-08"]
    assert h["items"][0]["v"] == 1.59 and h["items"][0]["a"] == 310.4
    assert len(h["events"]) == 1 and h["events"][0]["dividend_per_share"] == .1
    assert service.history("000001", "2024-05-07", "2024-05-08", limit=1)["items"] == h["items"][-1:]
    assert service.history("000001.SH")["status"] == "missing"
    assert len(service.history("920097")["items"]) == 1
    assert calls == list(service.KINDS)


def test_rolling_window_does_not_erase_older_revisions(dumps):
    rows, _ = dumps
    rows[service.RECENT] = [_bar(7, price=2.2), _bar(8)]
    first = service.refresh("2024-05-08")
    assert first["datasets"][service.RECENT]["corrected"] == 1
    rows[service.RECENT] = [_bar(8), _bar(9)]
    second = service.refresh("2024-05-09")
    assert second["rows"] == 5
    h = service.history("000001")
    assert [row["c"] for row in h["items"]] == [2., 2.2, 2., 2.]
    assert h["events"][-1]["t"] == "2024-05-09"


@pytest.mark.parametrize("bad", [
    [_bar(10), _bar(13)], [_bar(8), _bar(9), _bar(9)],
    [_bar(8), _bar(9, price=-1.)], [_bar(8), dict(_bar(9), adjusted="forward")],
])
def test_bad_replacement_leaves_published_view_untouched(dumps, bad, tmp_path):
    rows, _ = dumps
    service.refresh("2024-05-08")
    before = (tmp_path / "manifest.json").read_bytes()
    rows[service.RECENT] = bad
    with pytest.raises(service.ReferenceUnavailable):
        service.refresh("2024-05-09")
    assert before == (tmp_path / "manifest.json").read_bytes()
    assert service.status()["status"] == "partial"
    assert len(service.history("000001")["items"]) == 3


@pytest.mark.parametrize("url", [
    "https://elsewhere.invalid/example.parquet?signature=secret",
    "http://o.thsi.cn/x.parquet?signature=secret",
    "https://o.thsi.cn@bad.invalid/x.parquet?signature=secret",
    "https://o.thsi.cn:8999/x.parquet?signature=secret",
])
def test_no_redirect_or_credential_leak(tmp_path, monkeypatch, url):
    monkeypatch.setattr(net, "_ticket", lambda _: {"presigned_url": url})
    with pytest.raises(service.ReferenceUnavailable) as caught:
        net.download(service.BASE, tmp_path)
    assert "secret" not in str(caught.value) and not list(tmp_path.iterdir())


def test_resume_checks_etag_and_never_forwards_authorization(tmp_path, monkeypatch):
    headers_seen = []
    data = b"test content"
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    tag = f'"{digest}"'
    headers = {"ETag": tag, "Content-Length": str(len(data))}
    monkeypatch.setattr(net, "_ticket", lambda _: {
        "presigned_url": "https://o.thsi.cn/dump.parquet?signature=secret"})

    class Connection:
        def request(self, method, path, headers):
            headers_seen.append(headers)

        def getresponse(self):
            if len(headers_seen) == 1:
                self.status = 200
                self.raw = io.BytesIO(data[:2])
            else:
                self.status = 206
                headers.update({"Content-Length": str(len(data)-2),
                                "Content-Range": f"bytes 2-{len(data)-1}/{len(data)}"})
                self.raw = io.BytesIO(data[2:])
            self.getheader = headers.get
            self.read = self.raw.read
            return self

        def close(self):
            pass

    monkeypatch.setattr(net.http.client, "HTTPSConnection", lambda *a, **k: Connection())
    with pytest.raises(service.ReferenceUnavailable, match="short dump"):
        net.download(service.BASE, tmp_path)
    result = net.download(service.BASE, tmp_path)
    assert result["resumed_bytes"] == 2 and headers_seen[1]["If-Range"] == tag
    assert (tmp_path / result["file"]).read_bytes() == data
    assert all("X-api-key" not in h for h in headers_seen)
    assert "signature" not in json.dumps(result)


def test_missing_patch_never_silently_returns_superseded_close(dumps, tmp_path):
    rows, calls = dumps
    rows[service.RECENT] = [_bar(7, price=2.2), _bar(8)]
    result = service.refresh("2024-05-08")
    (tmp_path / result["datasets"][service.RECENT]["index"]).unlink()
    assert service.status()["status"] == "partial"
    assert service.history("000001")["status"] == "missing"
    assert service.history("000001")["items"] == []
    assert calls == list(service.KINDS)
