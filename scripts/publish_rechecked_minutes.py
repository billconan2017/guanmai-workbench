"""Publish validated, post-hoc Liangmai sessions without editing minute archives or PG."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

import pyarrow as pa
import pyarrow.parquet as pq

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "backend"))
from scripts import verify_minute_sessions as verify
from app.chart_feed.minute_pack import pack_path
from app.chart_feed.store import ParquetStore, _SCHEMA, _write_lock

ORIGIN = "liangmai_rechecked"
BARS = len(verify.TIMES)
BATCH = 32  # a stock's 241 timestamps always stay in one row group


def _collect(folder, day, refs):
    rejected = Counter()
    valid = {}
    first = datetime.fromisoformat(f"{day} 15:00:00").replace(tzinfo=verify.SH)
    for path in sorted(folder.glob("??????.json")):
        code = path.stem
        try:
            symbol = verify._ticker(code)
            if path.is_symlink() or symbol not in refs:
                rejected["no_reference"] += 1
                continue
            # The collector publishes each input by rename. Pin its contents
            # across the independent verification and both passes of the writer.
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if not verify._already_ready(path, code, day, refs[symbol]):
                rejected["unverified"] += 1
                continue
            if path.read_bytes() != raw:
                raise RuntimeError("receipt changed during verification")
            receipt = json.loads(raw)
            seen = datetime.fromisoformat(receipt["observed_at"])
            if not first <= seen <= verify._now():
                rejected["invalid_observation_time"] += 1
                continue
            if any((r["v"] == 0) != (r["a"] == 0) for r in receipt["items"]):
                rejected["inconsistent_zero_pair"] += 1
                continue
            valid[code] = (path, digest, round(seen.timestamp() * 1_000_000))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, FileNotFoundError):
            rejected["invalid_input"] += 1
    return valid, dict(rejected)


def _prior(path, day):
    if not path.exists():
        return {}
    with pq.ParquetFile(path) as src:
        meta = json.loads(src.schema_arrow.metadata[b"pack_receipt"])
        observed = meta["observed_us"]
        if (meta["origin"] != ORIGIN or meta["day"] != day or meta["adjustment"] != "n"
                or meta["grade"] != "import_time" or not src.schema_arrow.equals(_SCHEMA)
                or len(observed) != meta["symbols"] or len(observed) * BARS != src.metadata.num_rows):
            raise RuntimeError("invalid previous publication, leaving it untouched")
        return meta


def _batches(day, inputs, schema):
    symbols = sorted(inputs)
    for pos in range(0, len(symbols), BATCH):
        rows = []
        for code in symbols[pos:pos+BATCH]:
            path, expected, _ = inputs[code]
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise RuntimeError("receipt changed before publication")
            for r in json.loads(raw)["items"]:
                rows.append((code, day, r["t"], "1m", ORIGIN, r["o"], r["h"], r["l"], r["c"],
                             None, r["v"], r["a"], None, None, None))
        yield pa.Table.from_arrays([pa.array(column, type=field.type)
                                    for field, column in zip(schema, zip(*rows))], schema=schema)


def _replace(path, inputs, receipt):
    day = receipt["day"]
    schema = _SCHEMA.with_metadata({b"pack_receipt": json.dumps(receipt, separators=(",", ":")).encode()})
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".recheck-", delete=False) as fp:
        temp = Path(fp.name)
    try:
        with pq.ParquetWriter(temp, schema, compression="zstd", write_statistics=True) as writer:
            for batch in _batches(day, inputs, schema):
                writer.write_table(batch)
        # Verify every persisted value against the same validated receipts. No
        # date/symbol filter here: a spilled key must fail rather than disappear.
        with pq.ParquetFile(temp) as file:
            if (not file.schema_arrow.equals(schema, check_metadata=True)
                    or file.metadata.num_rows != receipt["rows"]):
                raise RuntimeError("invalid publication metadata")
            for i, expected in enumerate(_batches(day, inputs, schema)):
                if not file.read_row_group(i, use_threads=False).equals(expected):
                    raise RuntimeError("minute publication mismatch")
        with temp.open("rb") as fd:
            os.fsync(fd.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temp.unlink(missing_ok=True)


def publish(day=verify.DAY, *, root=None, incoming=None):
    root = Path(root) if root is not None else ParquetStore().root
    path = pack_path(root, day).with_name("rechecked.parquet")
    folder = Path(incoming or root.parent / "derived/minute_recheck") / day
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The archive importer uses this per-day lock as well. Never block receipt
    # collection for the duration of a pack build. Later arrivals join next run.
    with _write_lock(path.parent / "writer.lock"):
        before = _prior(path, day)
        valid, rejected = _collect(folder, day, verify._daily(day))
        failed = sum(1 for p in (folder / "failed").glob("??????.json") if p.stem not in valid)
        old = before.get("observed_us", {})
        observed = {code: valid[code][2] for code in valid}
        if any(observed.get(code, 0) < stamp for code, stamp in old.items()):
            raise RuntimeError("missing or older receipt, refusing a coverage regression")
        summary = dict(day=day, symbols=len(valid), rows=len(valid)*BARS, rejected=rejected,
                       failed=failed, added=len(valid)-len(old), changed=False)
        if not valid:
            return dict(summary, status="missing")
        fingerprint = hashlib.sha256(json.dumps(
            [(code, digest) for code, (_, digest, _) in valid.items()], separators=(",", ":")
        ).encode()).hexdigest()
        if fingerprint == before.get("fingerprint"):
            return dict(summary, status="ready", observed_at=before["observed_at"], fingerprint=fingerprint)
        newest = max(observed.values())
        observed_at = datetime.fromtimestamp(newest / 1_000_000, verify.SH).isoformat()
        receipt = dict(day=day, frequency="1m", origin=ORIGIN, api=verify.API, adjustment="n",
                       observed_at=observed_at, observed_us=observed, grade="import_time", clock="import_time",
                       published_at=verify._now().isoformat(), symbols=len(valid), rows=len(valid)*BARS,
                       volume_unit="lots", amount_unit="yuan", fingerprint=fingerprint, reference="fuyao")
        _replace(path, valid, receipt)
        summary.update(status="ready", changed=True, observed_at=observed_at, fingerprint=fingerprint)
        return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", default=verify.DAY, choices=[verify.DAY])
    result = publish(parser.parse_args().day)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["status"] == "ready" else 1)
