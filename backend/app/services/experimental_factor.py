"""Date-exact research-only projections. No gateway, model, account or database reads."""
from datetime import date, datetime
from math import isfinite
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo


def _read(path, day, kind):
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or data.get("day") != day or data.get("kind") != kind:
        raise ValueError
    items = data.get("items")
    if not isinstance(items, dict) or not items or any(
        not re.fullmatch(r"[0-9]{6}", k) or type(v) not in (int, float) or not isfinite(v) or v <= -1
        for k, v in items.items()
    ):
        raise ValueError
    if kind == "research":
        available = datetime.fromisoformat(data["available_at"])
        local = available.astimezone(ZoneInfo("Asia/Shanghai"))
        if (data.get("research_only") is not True or data["status"] not in ("ready", "partial")
                or data["model"] != "Kronos-base" or data["horizon"] != 5
                or available.tzinfo is None or available > datetime.now(ZoneInfo("Asia/Shanghai"))
                or local.isoformat()[:16] < day+"T15:00"
                or date.fromisoformat(data["target"]) <= date.fromisoformat(day)
                or data["backfilled"] != (local.date().isoformat() != day)):
            raise ValueError
    # Never expose model input arrays, realized prices or future evaluation labels.
    allowed = ("day","status","kind","built_at","available_at","backfilled","horizon","target",
               "items","missing","counts","research_only","model","version","run_id","input_sha256")
    return {k:data[k] for k in allowed if k in data}


def snapshot(day):
    research = Path(os.environ.get("GUANMAI_KRONOS_DAILY", Path.home()/".local/share/guanmai/research/kronos_daily"))
    legacy = Path(os.environ.get("GUANMAI_K0_RESULTS", Path.home()/".local/share/guanmai/research/kronos"))
    result = dict(day=day, status="missing", kind="retrospective", items={})
    try:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError
        for folder, kind in ((research, "research"), (legacy, "retrospective")):
            try:
                return _read(folder/"factors"/(day+".json"), day, kind)
            except FileNotFoundError:
                continue
    except (ValueError, OverflowError, KeyError, TypeError, OSError):
        return {**result, "reason":"本日实验结果未通过日期或格式核验"}
    return {**result, "reason":"本日尚无离线研究结果"}
