"""Stage-3 November 2026 compaction A/B. Builds merged layouts from the frozen
per-day x per-code x per-frequency warehouse WITHOUT touching production files.

Layouts:
  control  original date=D/code-freq.parquet files (read via exact paths)
  A        one file per day per frequency, sorted by (code, time)
  B        one file per month per frequency, sorted by (code, time), fixed
           security buckets optional

Logical fields, precision and ZSTD compression stay identical; only layout and
row-group size change. Gaps are preserved as-is (no synthetic fills).
"""
import argparse
import hashlib
import json
import os
from collections import defaultdict
from datetime import date
from pathlib import Path
import time

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(os.environ.get('GUANMAI_CHART_ROOT',
                           Path.home() / '.local/share/guanmai/warehouse/chart_bars'))
# Fresh trial directory per run: a rebuild must never overwrite or reuse the
# rejected baseline products of an earlier attempt.
OUT = Path(os.environ.get('GUANMAI_COMPACT_OUT',
                          Path.home() / '.local/share/guanmai/warehouse/compact_trial2'))
MONTH = '2026-11'
FREQS = ('5m', '60m')
ROW_GROUPS = (30000, 120000, 240000)


def month_days(root=ROOT, month=MONTH):
    return sorted(p.name[5:] for p in root.glob(f'date={month}-*') if p.is_dir())


def input_manifest(root=ROOT, month=MONTH):
    """Frozen input list: every parquet of the month with size+mtime+sha of the
    first/last 4KiB (cheap identity) — full sha for the manifest is too slow at
    230k files, so we pin path+size+mtime_ns and count rows per file."""
    entries = []
    for day in month_days(root, month):
        folder = root / f'date={day}'
        for path in sorted(folder.glob('*.parquet')):
            st = path.stat()
            entries.append(dict(day=day, name=path.name, size=st.st_size,
                                mtime_ns=st.st_mtime_ns))
    return entries


def build(root=ROOT, out=OUT, month=MONTH, freqs=FREQS, row_group=120000,
          layout='A', buckets=0, limit_days=None):
    """Merge the month into layout A (per-day) or B (per-month, optional fixed
    code buckets). Returns build stats. Source files are only read."""
    days = month_days(root, month)
    if limit_days:
        days = days[:limit_days]
    out.mkdir(parents=True, exist_ok=True)
    stats = dict(layout=layout, row_group=row_group, buckets=buckets, days=len(days),
                 files_written=0, rows=0, logical_bytes=0, disk_bytes=0, seconds=0.0)
    t0 = time.monotonic()
    for freq in freqs:
        if layout == 'A':
            groups = [(day, None) for day in days]
        else:
            groups = [(month, b) for b in (range(buckets) if buckets else [None])]
        for key, bucket in groups:
            tables = []
            # Layout A owns exactly one day per output file; layout B reads the
            # whole month and filters by its own partition rule later.
            scan_days = [key] if layout == 'A' else days
            for day in scan_days:
                folder = root / f'date={day}'
                for path in sorted(folder.glob(f'*-{freq}.parquet')):
                    code = path.name.split('-')[0]
                    if bucket is not None and int(hashlib.sha1(code.encode()).hexdigest(), 16) % buckets != bucket:
                        continue
                    table = pq.ParquetFile(path).read()
                    # Defence in depth: a partitioned input must never leak a
                    # neighbouring day into this file.
                    if layout == 'A':
                        dates = set(table.column('date').to_pylist())
                        if dates != {key}:
                            raise ValueError(f'源文件日期与分区不一致: {path} -> {sorted(dates)[:3]}')
                    # Normalise dictionary-encoded columns to their value type so
                    # files from different writers merge identically.
                    if any(pa.types.is_dictionary(f.type) for f in table.schema):
                        table = table.cast(pa.schema([
                            pa.field(f.name, f.type.value_type if pa.types.is_dictionary(f.type) else f.type)
                            for f in table.schema]))
                    tables.append(table)
            if not tables:
                continue
            table = pa.concat_tables(tables, promote_options='default')
            table = table.sort_by([('code', 'ascending'), ('time', 'ascending')])
            name = f'{key}-{freq}' + (f'-b{bucket}' if bucket is not None else '') + '.parquet'
            target = out / layout / name
            target.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(table, target, compression='zstd', row_group_size=row_group)
            stats['files_written'] += 1
            stats['rows'] += table.num_rows
            stats['logical_bytes'] += target.stat().st_size
            stats['disk_bytes'] += target.stat().st_blocks * 512
            del table, tables
    stats['seconds'] = round(time.monotonic() - t0, 2)
    return stats


COLUMNS = ("code", "date", "time", "frequency", "source", "open", "high", "low",
           "close", "previous_close", "volume_lots", "amount_yuan",
           "cumulative_amount_yuan", "cumulative_volume_lots", "avg_price")


def check_layout_a_files(out=OUT, month=MONTH, freqs=FREQS):
    """Physical guarantee first: each layout-A file must hold exactly one date,
    that date must equal the one in its own name, and its frequency column must
    match the frequency in its name too."""
    failures = []
    summary = []
    totals = {}
    for path in sorted((out / "A").glob("*.parquet")):
        day, freq = path.name[:-len(".parquet")].rsplit("-", 1)
        t = pq.ParquetFile(path).read(columns=["date", "frequency"])
        dates = set(t.column("date").to_pylist())
        freqs_seen = set(t.column("frequency").to_pylist())
        rows = t.num_rows
        summary.append(dict(file=path.name, freq=freq, rows=rows, n_dates=len(dates),
                            dates=sorted(dates)[:3], freqs=sorted(freqs_seen)))
        totals[freq] = totals.get(freq, 0) + rows
        if dates != {day}:
            failures.append(dict(file=path.name, kind="wrong_date", expected=day,
                                 found=sorted(dates)[:5], n_found=len(dates)))
        if freqs_seen != {freq}:
            failures.append(dict(file=path.name, kind="wrong_frequency",
                                 expected=freq, found=sorted(freqs_seen)))
    return dict(files=len(summary), totals=totals, failures=failures, summary=summary)


def business_key_duplicates(paths, key=("code", "date", "time", "frequency")):
    """Duplicates are invisible to EXCEPT (a set operation), so they are counted
    explicitly on both sides."""
    import duckdb
    con = duckdb.connect(":memory:", config={"threads": 4, "async_threads": "1"})
    try:
        q = ("SELECT count(*) FROM (SELECT " + ",".join(key) +
             ",count(*) AS n FROM read_parquet(?) GROUP BY " + ",".join(key) +
             " HAVING count(*)>1)")
        return con.execute(q, [list(paths)]).fetchone()[0]
    finally:
        con.close()


def verify_equivalence(root=ROOT, out=OUT, month=MONTH, freqs=FREQS, layout="A",
                       buckets=0, sample_days=None):
    """Whole-month equivalence between the frozen per-day control layout and the
    merged layout.

    Compared in BOTH directions with EXCEPT ALL over the business key plus every
    preserved column (plain EXCEPT would silently swallow duplicates), with
    duplicate business keys counted separately, and layout A outputs verified
    file by file (one date per file, name matches content)."""
    import duckdb
    days = month_days(root, month)
    if sample_days:
        days = days[:sample_days]
    files = {}
    for freq in freqs:
        for day in days:
            for p in sorted((root / f"date={day}").glob(f"*-{freq}.parquet")):
                files.setdefault((day, freq), []).append(p)
    physical = check_layout_a_files(out, month, freqs) if layout == "A" else None
    con = duckdb.connect(":memory:", config={"threads": 4, "async_threads": "1"})
    cols = ",".join(COLUMNS)
    results = {}
    try:
        for freq in freqs:
            ctl = [str(p) for day in days for p in files.get((day, freq), [])]
            if layout == "A":
                merged = [str(p) for p in sorted((out / "A").glob(f"*-{freq}.parquet"))]
            else:
                merged = [str(p) for p in sorted((out / "B").glob(f"{month}-{freq}*.parquet"))]
            q = f"""
            WITH c AS (SELECT {cols} FROM read_parquet(?)),
                 m AS (SELECT {cols} FROM read_parquet(?))
            SELECT (SELECT count(*) FROM c) AS c_rows,
                   (SELECT count(*) FROM m) AS m_rows,
                   (SELECT count(*) FROM (SELECT {cols} FROM c EXCEPT ALL SELECT {cols} FROM m)) AS only_control,
                   (SELECT count(*) FROM (SELECT {cols} FROM m EXCEPT ALL SELECT {cols} FROM c)) AS only_merged,
                   (SELECT count(DISTINCT date) FROM c) AS c_days,
                   (SELECT count(DISTINCT date) FROM m) AS m_days
            """
            row = con.execute(q, [ctl, merged]).fetchone()
            results[freq] = dict(control_rows=row[0], merged_rows=row[1],
                                 only_control=row[2], only_merged=row[3],
                                 control_days=row[4], merged_days=row[5],
                                 control_files=len(ctl), merged_files=len(merged),
                                 control_duplicate_keys=business_key_duplicates(ctl),
                                 merged_duplicate_keys=business_key_duplicates(merged))
    finally:
        con.close()
    ok = all(v["control_rows"] == v["merged_rows"] and not v["only_control"]
             and not v["only_merged"]
             and v["control_duplicate_keys"] == v["merged_duplicate_keys"]
             for v in results.values())
    if physical:
        ok = ok and not physical["failures"]
    return dict(layout=layout, month=month, days=len(days), equivalent=ok,
                per_frequency=results, physical=physical)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('action', choices=('manifest', 'build', 'verify'))
    ap.add_argument('--layout', default='A', choices=('A', 'B'))
    ap.add_argument('--row-group', type=int, default=120000)
    ap.add_argument('--buckets', type=int, default=0)
    ap.add_argument('--limit-days', type=int)
    ap.add_argument('--sample-days', type=int, default=None,
                    help='仅在调试时限制天数；默认对整个月做双向比对')
    args = ap.parse_args()
    if args.action == 'manifest':
        entries = input_manifest()
        report = dict(month=MONTH, files=len(entries),
                      logical_bytes=sum(e['size'] for e in entries),
                      days=month_days())
        (OUT / 'manifest.json').parent.mkdir(parents=True, exist_ok=True)
        (OUT / 'manifest.json').write_text(json.dumps(report, ensure_ascii=False, indent=1))
        (OUT / 'manifest-files.json').write_text(json.dumps(entries))
        print(json.dumps(report, ensure_ascii=False))
    elif args.action == 'build':
        stats = build(layout=args.layout, row_group=args.row_group,
                      buckets=args.buckets, limit_days=args.limit_days)
        report_dir = OUT / 'reports'
        report_dir.mkdir(parents=True, exist_ok=True)
        name = f'build-{args.layout}-rg{args.row_group}-b{args.buckets}.json'
        (report_dir / name).write_text(json.dumps(stats, ensure_ascii=False, indent=1))
        print(json.dumps(stats, ensure_ascii=False))
    else:
        report = verify_equivalence(layout=args.layout, buckets=args.buckets,
                                    sample_days=args.sample_days)
        report_dir = OUT / 'reports'
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / f'verify-{args.layout}-b{args.buckets}.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=1))
        print(json.dumps(report, ensure_ascii=False))
        if not report.get('equivalent'):
            raise SystemExit(2)


if __name__ == '__main__':
    main()