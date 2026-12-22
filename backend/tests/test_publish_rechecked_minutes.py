"""Real Parquet reader and offline receipts. No network, PG or production files."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys

import pyarrow.parquet as pq
import pytest

from app.chart_feed.minute_pack import read_packed
from app.chart_feed.store import ParquetStore
from app.market_hours import time_grid

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import publish_rechecked_minutes as publish


DAY = "2026-09-09"
SEEN = datetime.fromisoformat("2026-12-20T15:12:13.654321+08:00")
REF = (10, 10, 10, 10, 241, 241000)


def _receipt(code, at=SEEN):
    rows = [dict(t=f"{DAY} {t}:00", o=10, h=10, l=10, c=10, v=1, a=1000) for t in time_grid(1)]
    return dict(code=code, day=DAY, status="ready", observed_at=at.isoformat(),
                api="kline_vip_history", adjustment="n", items=rows)


@pytest.fixture
def files(tmp_path, monkeypatch):
    root = tmp_path / "chart_bars"
    folder = tmp_path / "derived/minute_recheck" / DAY
    folder.mkdir(parents=True)
    packed = root / f"date={DAY}" / "packed"
    packed.mkdir(parents=True)
    (packed / "1m.parquet").write_bytes(b"unchanged")
    monkeypatch.setattr(publish.verify, "_daily", lambda _: {f"600{i:03d}.SH": REF for i in range(40)})
    monkeypatch.setattr(publish.verify, "_now", lambda: SEEN + timedelta(days=1))
    return root, folder, packed / "rechecked.parquet"


def test_real_read_back_sorted_two_row_groups_and_no_rewrite(files):
    root, folder, path = files
    for i in reversed(range(33)):
        code = f"600{i:03d}"
        publish.verify._save(folder / f"{code}.json", _receipt(code, SEEN + timedelta(seconds=i)))
    first = publish.publish(DAY, root=root)
    assert first["changed"] and first["rows"] == 33 * 241
    with pq.ParquetFile(path) as artifact:
        assert artifact.num_row_groups == 2
        receipt = json.loads(artifact.schema_arrow.metadata[b"pack_receipt"])
        assert receipt["grade"] == receipt["clock"] == "import_time"
        assert receipt["origin"] == "liangmai_rechecked" and receipt["adjustment"] == "n"
        keys = [(r["code"], r["time"]) for r in artifact.read(columns=["code", "time"]).to_pylist()]
        assert keys == sorted(set(keys))
    rows, observed = read_packed(root, "600032", DAY, rechecked=True)
    assert len(rows) == 241 and observed == (SEEN + timedelta(seconds=32)).isoformat()
    assert rows[0]["volume_lots"] == 1 and rows[0]["amount_yuan"] == 1000
    assert all(r["source"] == "liangmai_rechecked" for r in rows)
    assert ParquetStore(root).read_frequency("600032", DAY, "1m") == rows
    stat = path.stat()
    again = publish.publish(DAY, root=root)
    assert not again["changed"] and again["added"] == 0 and again["fingerprint"] == first["fingerprint"]
    assert stat.st_mtime_ns == path.stat().st_mtime_ns and stat.st_ino == path.stat().st_ino
    assert path.with_name("1m.parquet").read_bytes() == b"unchanged"


@pytest.mark.parametrize("fault", ["partial", "wrong_date", "bad_daily", "wrong_code", "zero_pair",
                                  "not_ready", "future", "early", "no_zone", "missing_reference"])
def test_skips_bad_receipts(files, fault):
    root, folder, path = files
    code = "600039" if fault != "missing_reference" else "600999"
    doc = _receipt(code)
    if fault == "partial":
        doc["items"].pop()
    elif fault == "wrong_date":
        doc["items"][5]["t"] = "2026-09-08 09:35:00"
    elif fault == "bad_daily":
        doc["items"][5]["a"] = 9000
    elif fault == "wrong_code":
        doc["code"] = "000001"
    elif fault == "zero_pair":
        doc["items"][5]["v"] = 0
    elif fault == "not_ready":
        doc["status"] = "failed"
    elif fault == "future":
        doc["observed_at"] = (SEEN + timedelta(days=2)).isoformat()
    elif fault == "early":
        doc["observed_at"] = DAY + "T09:31:00+08:00"
    elif fault == "no_zone":
        doc["observed_at"] = DAY + "T15:00:00"
    publish.verify._save(folder / f"{code}.json", doc)
    publish.verify._save(folder / "failed/600020.json", _receipt("600020"))
    result = publish.publish(DAY, root=root)
    assert not path.exists() and result["status"] == "missing" and result["failed"] == 1
    assert sum(result["rejected"].values()) == 1


def test_concurrent_publishers_serialize_and_protect_coverage(files):
    root, folder, path = files
    one = folder / "600001.json"
    publish.verify._save(one, _receipt("600001"))
    with ThreadPoolExecutor(2) as pool:
        jobs = list(pool.map(lambda _: publish.publish(DAY, root=root), range(2)))
    assert sum(d["changed"] for d in jobs) == 1
    publish.verify._save(folder / "600002.json", _receipt("600002"))
    assert publish.publish(DAY, root=root)["added"] == 1
    original = path.read_bytes()
    publish.verify._save(one, _receipt("600001", SEEN - timedelta(hours=1)))
    with pytest.raises(RuntimeError, match="regression"):
        publish.publish(DAY, root=root)
    one.unlink()
    with pytest.raises(RuntimeError, match="regression"):
        publish.publish(DAY, root=root)
    assert path.read_bytes() == original


def test_atomic_failure_then_resume(files, monkeypatch):
    root, folder, path = files
    publish.verify._save(folder / "600001.json", _receipt("600001"))
    publish.publish(DAY, root=root)
    original = path.read_bytes()
    publish.verify._save(folder / "600002.json", _receipt("600002"))

    def fail(*args):
        raise OSError("disk error")

    with monkeypatch.context() as m:
        m.setattr(publish.os, "replace", fail)
        with pytest.raises(OSError, match="disk error"):
            publish.publish(DAY, root=root)
    assert not list(path.parent.glob(".recheck-*"))
    assert path.read_bytes() == original
    assert publish.publish(DAY, root=root)["symbols"] == 2
