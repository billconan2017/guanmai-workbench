"""Read-only rehearsal of the 12-14 auction poller frozen universe.

Uses the real previous-trading-day (2026-12-11) frozen review batch + paper
signals. No provider request, no writes. Output: evidence JSON.
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from app.services import auction_poll as ap


async def main():
    day = sys.argv[1] if len(sys.argv) > 1 else '2026-12-14'
    codes, groups, prov = await ap.frozen_universe(day)
    gate = await ap.trading_gate(day)
    out = dict(version=ap.VERSION, day=day, trading_gate_open=gate,
               window=[ap.WINDOW_START, ap.WINDOW_STOP], cadence=ap.CADENCE,
               backoff_cadence=ap.BACKOFF_CADENCE, backoff_streak=ap.BACKOFF_STREAK,
               source_age_limit=ap.SOURCE_AGE_LIMIT,
               total_codes=len(codes), groups=groups, provenance=prov,
               note='只读演练：名单冻结自前一交易日真实 wb_paper_batches.review + wb_paper_signals；'
                    '09:25硬停不再新发普通轮请求；最终撮合独立只读核验09:26四榜证据。'
                    '实盘验收在12-14周一09:15–09:25单独执行。')
    print(json.dumps(out, ensure_ascii=False, indent=1))
    from app.database import engine
    await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
