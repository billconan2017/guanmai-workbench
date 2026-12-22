"""Report source intervals from the local evidence store, without upstream requests or backfill."""
import argparse
import asyncio
import json
from pathlib import Path

from app.database import engine
from app.services.feed_cadence import report


async def main(args):
    try:
        data=await report(args.day,args.start,args.end)
        args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2))
        print(json.dumps({k:v for k,v in data.items() if k not in ('bins','details')},ensure_ascii=False))
    finally:
        await engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--day',required=True)
    parser.add_argument('--start',default='09:30')
    parser.add_argument('--end',default='11:30')
    parser.add_argument('--output',required=True,type=Path)
    asyncio.run(main(parser.parse_args()))
