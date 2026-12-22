"""Publish genuine intraday Liangmai sector inputs to the existing evidence stream.

The panel, the normal collector and the paper engine use the same raw stockpool
schemas. A display field, a different universe or a cached read is not a receipt.
"""
from __future__ import annotations

from datetime import datetime
import json

from sqlalchemy import text

from app.services.data_evidence import SH, quote_time
from app.services.market_panels import qualified_source
from app.liangmai.parsing import records, source_date

POOL_KEYS = ('stockpool_limit_up', 'stockpool_broken_board')


def pool_rows(api, payload, day, received):
    """Same checks for direct collection and the intraday panel, before publication."""
    from app.chart_feed.panel_windows import as_of_rows
    rows = records(payload)
    if not rows or not all(isinstance(r, dict) for r in rows):
        return None
    if qualified_source(api, payload, day, received) != rows or as_of_rows(rows, received) != rows:
        return None
    if any(r.get(f) and source_date(r[f]) != day for r in rows for f in ('date','trade_date','tradeDate')):
        return None
    if day == received.date().isoformat() and any(
        str(r.get(f, '')).isdigit() and str(r[f]).zfill(6) > received.strftime('%H%M%S')
        for r in rows for f in ('fbt', 'lbt')
    ):
        return None
    return rows


def checked_pools(day, snapshot, attempt, now):
    """Validate independent receipt clocks. Never redate a replay or local re-read."""
    from app.chart_feed.panel_windows import INTERVALS, session_minutes
    if (not snapshot or now.date().isoformat() != day or not session_minutes(now)
            or snapshot.body.get('day') != day or snapshot.body.get('snapshot_kind') != 'intraday'):
        return {}
    checked = quote_time(snapshot.checked_at)
    started = quote_time(attempt.get('attempt_at'))
    finished = quote_time(attempt.get('finished_at'))
    if (not checked or not started or not finished or started.date() != now.date()
            or not started <= finished <= checked <= now):
        return {}
    result = {}
    for key in POOL_KEYS:
        proof = attempt.get('source_receipts', {}).get(key, {})
        rows, raw_at = snapshot.sources.get(key, (None, None))
        at = quote_time(raw_at)
        wire = quote_time(proof.get('at'))
        if (proof.get('source') != 'gateway' or proof.get('verified') is not True
                or proof.get('code') not in (0, '0') or not proof.get('remote_calls')
                or key in attempt.get('errors', {}) or not at or not wire
                or not started <= at <= wire <= finished
                or (now-at).total_seconds() > INTERVALS['mood-snapshot']
                or not isinstance(rows, list) or not rows
                or proof.get('verified_rows') != len(rows) or proof.get('raw_rows') != len(rows)):
            continue
        if pool_rows(key, rows, day, at) != rows:
            continue
        result[key] = (rows, at)
    return result


async def publish_pools(day, snapshot, attempt):
    """Atomic compare-and-publish. A slow panel cannot replace a newer direct receipt.

    Current evidence ages from gateway receipt. History becomes visible only
    at database publication, never retroactively at a past trading decision.
    """
    from app.database import engine
    verified = checked_pools(day, snapshot, attempt, datetime.now(SH))
    if not verified:
        return []
    updates = []
    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL lock_timeout='400ms'"))
        await conn.execute(text("SET LOCAL statement_timeout='2s'"))
        for api, (rows, at) in verified.items():
            values = dict(api=api, day=day, stamp=at, n=len(rows),
                          body=json.dumps(rows, ensure_ascii=False, allow_nan=False))
            # Never resurrect a superseded receipt, including after a failed direct pull.
            saved = (await conn.execute(text("""
                INSERT INTO wb_evidence(api,trade_date,status,payload,row_count,message,fetched_at)
                VALUES (:api,:day,'ready',CAST(:body AS jsonb),:n,'量脉盘中股池原始收件',:stamp)
                ON CONFLICT(api,trade_date) DO UPDATE SET
                    status=EXCLUDED.status, payload=EXCLUDED.payload, row_count=EXCLUDED.row_count,
                    message=EXCLUDED.message, fetched_at=EXCLUDED.fetched_at
                WHERE wb_evidence.fetched_at < EXCLUDED.fetched_at
                RETURNING fetched_at
            """), values)).first()
            if not saved:
                continue
            receipt = (await conn.execute(text("""
                INSERT INTO wb_evidence_history(api,trade_date,status,payload,row_count,fetched_at)
                VALUES (:api,:day,'ready',CAST(:body AS jsonb),:n,clock_timestamp())
                RETURNING id,fetched_at
            """), values)).one()
            updates.append(dict(api=api, count=len(rows), source_received=at.isoformat(),
                                published=receipt.fetched_at.astimezone(SH).isoformat(), receipt=receipt.id))
    return updates
