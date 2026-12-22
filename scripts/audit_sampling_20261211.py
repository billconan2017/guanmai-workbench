"""Fixed 100-stock sampling audit for one trading day, by code+minute.

Read-only. Counts real distinct sampled minutes per 5-minute bucket from the
authoritative observation ledger (wb_feed_observation joined to wb_feed_receipt)
and from wb_market_minute. Repeat snapshots never count as new samples; native
5m candles are never minute observations. Reports missing minutes, source
instants and quality so a before/after comparison uses the identical sample.

Usage:
  PYTHONPATH=backend .venv/bin/python scripts/audit_sampling_20261211.py \
      --day 2026-12-11 --out report.json [--sample sample.json]
"""
import argparse
import asyncio
import json
from collections import defaultdict
from datetime import datetime, time, timedelta

from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH, quote_time

SESSIONS = ((time(9, 30), time(11, 30)), (time(13, 0), time(15, 0)))
BUCKET = timedelta(minutes=5)


def buckets(day):
    out = []
    for begin, end in SESSIONS:
        t = datetime.combine(day, begin, SH)
        stop = datetime.combine(day, end, SH)
        while t < stop:
            out.append(t)
            t += BUCKET
    return out  # 24 morning + 24 afternoon = 48


async def pick_sample(c, day, n=100):
    """Deterministic: the n codes with the most ok observations that day."""
    rows = (await c.execute(text("""
        SELECT ob.code, count(*) AS ok_n
        FROM wb_feed_observation ob JOIN wb_feed_receipt r USING(evidence_id)
        WHERE r.trade_date=:day AND ob.quality='ok'
        GROUP BY ob.code ORDER BY ok_n DESC, ob.code LIMIT :n"""),
        dict(day=datetime.fromisoformat(day).date(), n=n))).all()
    return [r[0] for r in rows]


async def audit(day, sample):
    day_d = datetime.fromisoformat(day).date()
    grid = buckets(day_d)
    async with engine.connect() as c:
        if sample is None:
            sample = await pick_sample(c, day)
        # Authoritative per-code per-minute distinct ok source instants.
        obs = (await c.execute(text("""
            SELECT ob.code, ob.minute, ob.source_at, ob.quality
            FROM wb_feed_observation ob JOIN wb_feed_receipt r USING(evidence_id)
            WHERE r.trade_date=:day AND ob.code=ANY(:codes)
            ORDER BY ob.code, ob.minute, ob.source_at"""),
            dict(day=day_d, codes=sample))).all()
        # Stored minute rows (what the execution path actually reads).
        mins = (await c.execute(text("""
            SELECT code, minute, source_at, first_source_at, quality, observed_at
            FROM wb_market_minute WHERE trade_date=:day AND code=ANY(:codes)
            ORDER BY code, minute"""), dict(day=day_d, codes=sample))).all()
    by_code_obs = defaultdict(lambda: defaultdict(list))
    for code, minute, source_at, quality in obs:
        by_code_obs[code][quote_time(minute)].append(
            dict(source_at=quote_time(source_at).isoformat(), quality=quality))
    by_code_min = defaultdict(dict)
    for code, minute, source_at, first_source_at, quality, observed_at in mins:
        by_code_min[code][quote_time(minute)] = dict(
            source_at=quote_time(source_at).isoformat(),
            first_source_at=quote_time(first_source_at).isoformat(),
            quality=quality, observed_at=quote_time(observed_at).isoformat())
    results = []
    for code in sample:
        obs_m = by_code_obs[code]
        stored = by_code_min[code]
        per_bucket = []
        for start in grid:
            slots = [start + timedelta(minutes=i) for i in range(5)]
            sampled, missing, detail = [], [], []
            for t in slots:
                entries = obs_m.get(t, [])
                ok_stamps = sorted({e['source_at'] for e in entries if e['quality'] == 'ok'})
                row = stored.get(t)
                if ok_stamps:
                    sampled.append(t.strftime('%H:%M'))
                else:
                    missing.append(t.strftime('%H:%M'))
                detail.append(dict(
                    minute=t.strftime('%H:%M'),
                    ok_source_instants=ok_stamps,
                    other_observations=[e for e in entries if e['quality'] != 'ok'],
                    stored_quality=row['quality'] if row else None,
                    stored_source_at=row['source_at'] if row else None,
                    note=('真实采样' if ok_stamps else
                          ('仅重复/无效快照，不计新采样' if entries else
                           ('存储行非ok（backfill/repeat不冒充采样）' if row else '无任何观测记录')))))
            per_bucket.append(dict(
                bucket=start.strftime('%H:%M'), end=(start + BUCKET).strftime('%H:%M'),
                sampled_minutes=len(sampled), complete=len(sampled) >= 4,
                missing_minutes=missing, minutes=detail))
        complete = sum(b['complete'] for b in per_bucket)
        results.append(dict(code=code, buckets_total=len(grid), buckets_complete=complete,
                            buckets=per_bucket))
    total = len(results) * len(grid)
    done = sum(r['buckets_complete'] for r in results)
    return dict(version='sampling-audit-v1', day=day, generated_at=datetime.now(SH).isoformat(),
                sample_size=len(sample), sample=sample,
                rule='每5分钟桶≥4个有效不同采样分钟(wb_feed_observation quality=ok)；repeat/invalid/backfill不计；原生5m不冒充分钟观测',
                buckets_complete=done, buckets_total=total,
                complete_ratio=round(done / total, 4) if total else None,
                results=results)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--day', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--sample', help='JSON list of codes; omit to pick deterministically')
    args = ap.parse_args()
    sample = json.load(open(args.sample)) if args.sample else None
    report = await audit(args.day, sample)
    with open(args.out, 'w') as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(f"day={report['day']} sample={report['sample_size']} "
          f"complete={report['buckets_complete']}/{report['buckets_total']} "
          f"ratio={report['complete_ratio']}")


if __name__ == '__main__':
    asyncio.run(main())
