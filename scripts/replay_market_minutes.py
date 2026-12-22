"""Materialize genuine, previously received snapshot batches into the minute warehouse.

Run with the service's PG_* settings and PYTHONPATH=backend. Replaying the same
day is safe. No provider requests or paper-account updates are made.
"""
import argparse
import asyncio
import json
from datetime import date

from sqlalchemy import text
from app.database import engine
from app.services.market_minute_store import replay_receipt, write_snapshot


async def replay(day):
    # Use one payload at a time. Use each batch's original receive time, including
    # on a later repair, so as-of reads cannot see the batch before it arrived.
    async with engine.connect() as conn:
        batches = (await conn.execute(text("""
          SELECT e.id,e.fetched_at,r.evidence_id AS receipt_id FROM wb_evidence_history e
          LEFT JOIN wb_feed_receipt r ON r.evidence_id=e.id
          WHERE e.api='market_snapshot_all' AND e.trade_date=:day AND e.status IN ('ready','local')
          ORDER BY coalesce(r.observed_at,e.fetched_at),e.id
        """), {"day":day})).all()
    changed = 0
    for batch in batches:
        if batch.receipt_id is None:
            async with engine.connect() as conn:
                payload = (await conn.execute(text(
                    "SELECT payload FROM wb_evidence_history WHERE id=:id"
                ), {"id":batch.id})).scalar_one()
            affected = await write_snapshot(day,payload,batch.fetched_at)
        else:
            affected = await replay_receipt(day,batch.receipt_id)
        changed += affected
        print(json.dumps({"evidence_id":batch.id,"received_at":batch.fetched_at.isoformat(),
                          "affected":affected}),flush=True)
    print(json.dumps({"day":day,"successful_batches":len(batches),"affected":changed}),flush=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day",type=lambda s:date.fromisoformat(s).isoformat())
    args=parser.parse_args()
    asyncio.run(replay(args.day))
