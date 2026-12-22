"""Print a reproducible, local-only pre-open and final-auction audit."""
import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.services.auction_recheck import engine, report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True, type=date.fromisoformat)
    parser.add_argument('--as-of', required=True, help='ISO timestamp, Shanghai time by default')
    args = parser.parse_args()
    try:
        result = await report(args.day.isoformat(), args.as_of)
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        await engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    asyncio.run(main())
