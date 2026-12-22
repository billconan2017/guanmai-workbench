"""Read-only prerequisite check using the published data gate and local exchange calendar."""
import argparse
import asyncio
from datetime import date, datetime
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
if __name__ == "__main__":
    os.environ.setdefault("PG_HOST", str(Path.home() / ".local/share/guanmai/postgres/socket"))
    os.environ.setdefault("PG_PORT", "55440")
    os.environ.setdefault("PG_DATABASE", "postgres")

# Re-export the original pure helpers for existing offline callers.
from app.services.holdout_comparison import (SH, START, TARGETS, FIELDS, check, digest,
                                             inspect_day, matches, timestamp, report_view,
                                             Holdout, comparison)


async def main():
    from app.database import engine
    from app.services.market_session import stored_calendar
    from sqlalchemy.exc import SQLAlchemyError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--as-of", type=timestamp)
    parser.add_argument("--output", type=Path)
    holdout = parser.add_mutually_exclusive_group()
    holdout.add_argument("--holdout", type=Path, help="本地配对样本 JSON，仅在门槛通过后读取")
    holdout.add_argument("--holdout-schema", action="store_true", help="导出样本格式，无需访问数据库")
    args = parser.parse_args()
    if args.holdout_schema:
        print(json.dumps(Holdout.model_json_schema(), ensure_ascii=False, indent=2))
        return 0
    if not args.day:
        parser.error("必须指定 --day")
    if not args.as_of or args.as_of > datetime.now(SH):
        parser.error("--as-of 必须含时区且不晚于当前时间")
    try:
        if args.holdout:
            decision = await comparison(args.day.isoformat(), as_of=args.as_of, source=args.holdout)
        else:
            try:
                calendar = await stored_calendar()
            except (SQLAlchemyError, OSError):
                calendar = []
            try:
                report = report_view(args.day)
            except (ValueError, TypeError, AttributeError, KeyError):
                report = {}
            decision = check(report, calendar, args.day, args.as_of)
    finally:
        await engine.dispose()
    payload = json.dumps(decision, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return int(decision["status"] != "ready" if args.holdout else decision["frozen"])


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
