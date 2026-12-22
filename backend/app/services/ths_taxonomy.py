"""Whole-market THS industry taxonomy from the local reference snapshot.

The snapshot is produced by scripts/build_ths_taxonomy.py (read-only against
the legacy research DB) and refreshed by a daily timer. Loading is lazy,
mtime-aware and thread-safe: _score_screen runs inside asyncio.to_thread, so
this module must stay synchronous and never touch the async engine.

Honesty rules:
  * 881 boards are THS 二级行业 with real per-stock membership.
  * 884 boards are 三级细分 catalog + parent edges only; per-stock level-3
    membership has no data source, so it is never invented.
  * Every classification carries its vintage; it is a current reference,
    not point-in-time evidence for historical stock picking.
"""
import json
import os
import threading
from pathlib import Path

_LOCK = threading.Lock()
_STATE = {"path": None, "mtime": None, "data": None}


def snapshot_path():
    override = os.environ.get("THS_TAXONOMY_PATH")
    if override:
        return Path(override)
    state = os.environ.get("GUANMAI_STATE") or str(Path.home() / ".local/share/guanmai/postgres")
    return Path(state) / "reference/ths_taxonomy.json"


def load():
    """Return the snapshot dict, or an empty shell when missing/unreadable."""
    path = snapshot_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = None
    with _LOCK:
        if _STATE["data"] is not None and _STATE["path"] == str(path) and _STATE["mtime"] == mtime:
            return _STATE["data"]
        data = {"stocks": {}, "industries": [], "detail_catalog": [], "source": {}}
        if mtime is not None:
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("stocks"), dict):
                    data = parsed
            except (OSError, ValueError):
                pass  # A torn or absent snapshot degrades to 未归类, never crashes.
        _STATE.update(path=str(path), mtime=mtime, data=data)
        return data


def reset():
    with _LOCK:
        _STATE.update(path=None, mtime=None, data=None)


def classify(code):
    """One stock's reference classification; None when the snapshot lacks it."""
    entry = load()["stocks"].get(str(code or "").strip())
    if not entry or not entry.get("industry"):
        return None
    return entry


def industries(limit=12):
    """Whole-market industry counts with 884 children, largest first."""
    return load()["industries"][:limit]


def source_note():
    src = load().get("source") or {}
    asof = src.get("members_asof")
    if not asof:
        return None
    return f"同花顺行业本地快照 · 成员截至 {asof} · 881二级有成员，884三级仅目录；非历史时点证据"
