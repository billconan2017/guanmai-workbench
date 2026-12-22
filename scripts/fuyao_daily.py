#!/usr/bin/env python3
"""Independent THS unadjusted daily warehouse. No trade or scheduling writes."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.services import fuyao_daily as daily


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--full", action="store_true", help="refresh base as well as recent bars and events")
    action.add_argument("--status", action="store_true", help="show local coverage only")
    action.add_argument("--code", help="read a local historical series only")
    parser.add_argument("--day", help="required latest trading day, e.g. 2026-12-18")
    parser.add_argument("--start", help="first date for --code")
    parser.add_argument("--end", help="last date for --code")
    parser.add_argument("--limit", type=int, default=3000)
    args = parser.parse_args()
    try:
        if args.code:
            result = daily.history(args.code, args.start, args.end, args.limit)
        elif args.status:
            result = daily.status()
        else:
            result = daily.refresh(args.day, full=args.full)
    except daily.ReferenceUnavailable as exc:
        result = dict(status="error", reason=str(exc))
    except (ValueError, OSError) as exc:
        result = dict(status="error", reason=type(exc).__name__)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
