"""Stage-1 acceptance: real single-day edge writes around the cutover window.

Runs the production write path (ParquetStore.upsert) and the real migration
script (scripts/migrate_partition_index.py shadow/cutover/rollback/verify)
against an ISOLATED copy of one live day, then exercises three synchronous
points:

  S1  migration scan has passed the partition (index built, not yet switched)
  S2  the switch flag is about to be committed (writers still legacy)
  S3  a rollback is syncing index -> legacy layout

At each point we write a brand-new minute, a revision of an existing minute and
a late-arriving earlier minute, then reconcile after the switch and after the
rollback. Also covers the gap scenario (10:00 and 10:02 arrived, 10:01 missing)
and two interruption points (data written but watermark not committed; watermark
committed but task not returned) resumed under the same task identity.

Nothing here touches the production warehouse: the root is a copy under a temp
directory and every write goes through the normal store API.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from app.chart_feed.models import BarBatch            # noqa: E402
from app.chart_feed.partition_index import PartitionIndex  # noqa: E402
from app.chart_feed.store import ParquetStore, _read_file, _write_lock  # noqa: E402
from app.services.data_evidence import SH             # noqa: E402

CODE = '600658'
FREQ = '5m'
LIVE_ROOT = Path.home() / '.local/share/guanmai/warehouse/chart_bars'
MIGRATE = Path(__file__).resolve().parent / 'migrate_partition_index.py'


def row(day, hm, price, *, source='accept', code=CODE):
    return dict(code=code, date=day, time=f'{day} {hm}:00', frequency=FREQ, source=source,
                open=price, high=price, low=price, close=price, previous_close=price - 0.2,
                volume_lots=1.0, amount_yuan=1000.0)


def batch(day, rows, observed, *, code=CODE):
    return BarBatch(code, FREQ, rows, dict(observed_at=observed, warnings=[], date=day))


def at(day, hm, second=0):
    return f'{day}T{hm}:{second:02d}+08:00'


def read_rows(store, day, code=CODE):
    path = store._path(code, day, FREQ)
    if not path.exists():
        return [], {}
    rows, quality = _read_file(path)
    return rows, quality


def by_time(rows):
    return {r['time'][11:16]: r for r in rows}


def _indexed_keys(root, day):
    """(code, frequency) pairs the day index already knows, if the day is migrated."""
    db = root / '_index' / f'date={day}.sqlite'
    if not db.is_file():
        return set()
    import sqlite3
    with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as conn:
        return {(code, freq) for code, freq in
                conn.execute('select code, frequency from partitions')}


def migrate(command, day, root, extra=()):
    cmd = [sys.executable, str(MIGRATE), command, '--day', day, '--root', str(root),
           *extra]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return dict(command=command, code=proc.returncode,
                out=(proc.stdout or '').strip()[-800:], err=(proc.stderr or '').strip()[-800:])


def copy_day(live_root, work_root, day):
    src = live_root / f'date={day}'
    dst = work_root / f'date={day}'
    dst.mkdir(parents=True, exist_ok=True)
    copied = 0
    for path in sorted(src.glob(f'*-{FREQ}.parquet')):
        shutil.copy2(path, dst / path.name)
        copied += 1
    return copied


def write_three(store, day, tag, prices, observed, **kwargs):
    """New minute + revision of an existing minute + late earlier minute."""
    new_min, rev_min, late_min = prices['new_min'], prices['rev_min'], prices['late_min']
    # validate_session(now=seen) drops bars ending after the observation stamp,
    # so the collection time must follow the minute it carries.
    hh, mm = int(new_min[:2]), int(new_min[3:])
    if not kwargs.get('keep_stamp'):
        observed = f'{day}T{hh:02d}:{mm:02d}:30+08:00'
    # validate_session(now=seen) drops bars that end after the observation time,
    # so the collection stamp must follow the minute it carries.
    hh, mm = int(new_min[:2]), int(new_min[3:])
    obs = f'{day}T{hh:02d}:{mm:02d}:30+08:00'
    skip_stamp = kwargs.pop('skip_stamp', False)
    if not skip_stamp:
        observed = obs
    before, _ = read_rows(store, day)
    seen = by_time(before)
    changes = {}
    if new_min not in seen:
        changes['new_minute'] = store.upsert(batch(day, [row(day, new_min, tag)], observed))
    if rev_min in seen:
        changes['revision'] = store.upsert(
            batch(day, [row(day, rev_min, seen[rev_min]['close'] + tag)], observed))
    if late_min not in seen:
        changes['late_minute'] = store.upsert(batch(day, [row(day, late_min, tag)], observed))
    after, quality = read_rows(store, day)
    live = by_time(after)
    # Content, not just counts: a write that "succeeded" but landed with the
    # wrong price or a stale revision would pass a row-count check.
    return dict(tag=tag, changes=changes, rows=len(after),
                observed_at=quality.get('observed_at'),
                has_new=new_min in live, has_late=late_min in live,
                new_close=live.get(new_min, {}).get('close'),
                late_close=live.get(late_min, {}).get('close'),
                rev_close=live.get(rev_min, {}).get('close'),
                rev_expected=(seen[rev_min]['close'] + tag) if rev_min in seen else None,
                rev_ok=rev_min in seen and rev_min in live and
                       abs(live[rev_min]['close'] - (seen[rev_min]['close'] + tag)) < 1e-9,
                new_ok=new_min not in seen and abs(live.get(new_min, {}).get('close', 0) - tag) < 1e-9
                if new_min not in seen else None,
                late_ok=late_min not in seen and abs(live.get(late_min, {}).get('close', 0) - tag) < 1e-9
                if late_min not in seen else None,
                watermark_advanced=bool(quality.get('observed_at') and
                                        (not before or quality['observed_at'] >=
                                         max(r['time'] for r in before))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--day', default='2026-12-10')
    ap.add_argument('--live-root', type=Path, default=LIVE_ROOT)
    ap.add_argument('--work-root', type=Path,
                    default=Path('/tmp/guanmai-accept') / 'edge')
    ap.add_argument('--keep', action='store_true')
    ap.add_argument('--cut-bars', type=int, default=1,
                    help='trim isolated copy to first N bars')
    args = ap.parse_args()
    day = args.day
    work = args.work_root / day.replace('-', '')
    if work.exists() and not args.keep:
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    report = dict(day=day, work_root=str(work), started_at=datetime.now(SH).isoformat(),
                  points={}, verifications={}, gaps={}, interruptions={})

    copied = copy_day(args.live_root, work, day)
    store = ParquetStore(work)
    base, base_quality = read_rows(store, day)
    times = sorted(by_time(base))
    report['baseline'] = dict(copied_files=copied, rows=len(base),
                              observed_at=base_quality.get('observed_at'),
                              first=times[0] if times else None,
                              last=times[-1] if times else None)
    if len(times) < 3:
        raise SystemExit(f'隔离副本行数不足: {len(times)}')
    # Pick minutes that exist (for revisions) and minutes that do not (new/late).
    present = set(times)
    from app.chart_feed.validation import validate_session
    from app.chart_feed.store import _replace
    # Trim the isolated copy to the first bar so that later minutes are genuine
    # NEW minutes (a minute is only written at or after the published watermark)
    # and an earlier missing minute is a genuine LATE arrival.
    cut = int(args.cut_bars)
    if cut and len(times) > cut:
        keep = set(times[:cut])
        trimmed = [r for r in base if r['time'][11:16] in keep]
        stamped = dict(base_quality)
        stamped['observed_at'] = at(day, times[cut - 1], 30)
        _replace(store._path(CODE, day, FREQ), trimmed, stamped)
        base, base_quality = read_rows(store, day)
        times = sorted(by_time(base))
        report['baseline']['trimmed_to'] = dict(bars=len(times), last=times[-1],
                                                observed_at=base_quality.get('observed_at'))

    minutes = [f'{h:02d}:{m:02d}' for h in range(9, 16) for m in range(0, 60, 5)]
    probe = 10.0

    def on_grid(hm):
        candidate = dict(code=CODE, date=day, time=f'{day} {hm}:00', frequency=FREQ,
                         source='accept', open=probe, high=probe, low=probe, close=probe,
                         previous_close=probe, volume_lots=1.0, amount_yuan=1.0)
        try:
            out = validate_session(CODE, day, FREQ, [candidate],
                                   now=datetime.fromisoformat(f'{day}T{hm}:30+08:00'))
            return len(out.rows) == 1
        except Exception:
            return False

    last = times[-1]
    later = [t for t in minutes if on_grid(t) and t > last]
    # After the watermark: new minutes. Before it: late arrivals (must be refused).
    absent = later
    if len(absent) < 8:
        raise SystemExit(f'水位之后的网格空槽不足: {len(absent)}')
    # late_min must be a minute the session does not have yet but that sits at or
    # before the current watermark: that is what "late arrival" means. Pointing it
    # at another future slot made the late scenario write an ordinary new minute.
    late_candidates = [t for t in minutes if on_grid(t) and t not in present and t <= last]
    prices = dict(new_min=absent[0], rev_min=times[0],
                  late_min=late_candidates[0] if late_candidates else absent[1])
    report['plan'] = dict(prices=prices, absent=absent[:8], present_count=len(present),
                          last_watermark=last,
                          before_watermark_note='早于水位的新分钟会被拒绝，属预期')
    # Isolation copies are trimmed to a single bar, so the revision target is
    # always the same (and only) published minute; new/late slots walk forward.
    # Every point gets its own new-minute slot after the watermark, chosen in
    # increasing time order so each step's observation stamp is newer than the
    # previous one (a stale stamp would let the fence drop the row).
    rev_min = times[0]
    new_slots = absent[2:]
    if len(new_slots) < 6:
        raise SystemExit(f'新增分钟槽不足: {len(new_slots)}')
    late_slot = prices['late_min']
    slots = dict(a=(new_slots[0], rev_min, late_slot),
                 b=(new_slots[1], rev_min, None),
                 c=(new_slots[2], rev_min, None))
    # One strictly increasing observation stamp per write point: a stamp that
    # does not advance is fenced out, which would silently drop the write.
    stamps = [at(day, slots[k][0], 30) for k in ('a', 'b', 'c', 'c')]
    if stamps != sorted(stamps):
        raise SystemExit(f'写入点采集时刻必须严格递增: {stamps}')
    stamp_iter = iter(stamps)

    fence = work / '.accept-fence.lock'

    def migrate_locked(command, extra=()):
        # The migration script and this driver both touch the same partitions;
        # serialize them so a shadow snapshot can never race a live write.
        # The explicit flock matters: the driver keeps partition and index
        # connections open, and Python's pooled SQLite/Parquet handles do not
        # interlock with the child's fcntl locks on their own.
        guard = work / '.accept-migrate.lock'
        with _write_lock(guard):
            return migrate(command, day, work, extra)

    def legacy_state(label):
        rows, quality = read_rows(store, day)
        return dict(label=label, rows=len(rows),
                    times=[r['time'][11:16] for r in rows][:8],
                    status=quality.get('status'),
                    observed_at=quality.get('observed_at'))

    def snapshot_probe(label):
        """Read the partition exactly like the migration does, without writing."""
        import importlib.util
        spec = importlib.util.spec_from_file_location('mig_probe',
                                                      str(Path(__file__).resolve().parent /
                                                          'migrate_partition_index.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        record, _expected, _anom = module.stable_snapshot(store, day, f'{CODE}-{FREQ}')
        return dict(label=label, snapshot_rows=record['row_count'],
                    max_seen_at=record['max_seen_at'], status=record['status'])

    def index_state(label):
        entry = PartitionIndex(work, day)
        record = entry.get(CODE, FREQ) if entry.path.is_file() else None
        return dict(label=label, switched=entry.switched() if entry.path.is_file() else None,
                    row_count=record and record['row_count'],
                    max_seen_at=record and record['max_seen_at'],
                    verified_through=record and record['verified_through'],
                    missing_times=record and json.loads(record['missing_times'])[:3])
    report.setdefault('index_states', []).append(index_state('before_shadow'))
    report.setdefault('probes', []).append(dict(legacy=legacy_state('before_shadow'),
                                              snapshot=snapshot_probe('before_shadow')))

    # ---- S1: index exists for the day but the switch is still off ----------
    shadow = migrate_locked('shadow')
    idx = PartitionIndex(work, day)
    # Writes that land between shadow and cutover are picked up by the cutover's
    # own pre-switch reconciliation (per-partition flock, re-snapshot, refresh).
    # Re-running shadow here makes the index catch up explicitly so S2 measures
    # the switch itself rather than the lag of a stale shadow snapshot.
    shadow_reconcile = migrate_locked('shadow')
    report['index_states'].append(index_state('after_shadow_reconcile'))
    report.setdefault('probes', []).append(dict(legacy=legacy_state('after_reconcile'),
                                              snapshot=snapshot_probe('after_reconcile')))
    report['points']['S1'] = dict(step=shadow, reconcile=shadow_reconcile,
                                  switched=idx.switched() if idx.path.is_file() else None)

    early_slot = next((t for t in minutes if on_grid(t) and t < last and t not in present),
                      times[0])
    early = dict(new_min=early_slot, rev_min=times[0], late_min=early_slot)
    early_before = write_three(store, day, 9.99, early, at(day, '15:00', 30))
    report['points']['before_watermark'] = dict(
        write=early_before,
        note='水位之前的分钟必须被拒绝；与 after-watermark 的写入对照')

    # ---- S1 write: index is built but switched=0 ----------------------------
    # Must come after the slots/prices above: writing to the live watermark fence
    # before the plan exists silently reused the partition base minute and the
    # legacy path never advanced the index.
    s1_write = write_three(store, day, 1.11, dict(
        new_min=slots['a'][0], rev_min=slots['a'][1], late_min=slots['a'][2]), next(stamp_iter))
    report['points']['S1']['write'] = s1_write
    report.setdefault('probes', []).append(dict(legacy=legacy_state('after_s1_write'),
                                              snapshot=snapshot_probe('after_s1_write')))

    # ---- S2: switch flag about to be committed (cutover right after) -------
    # S2 reuses slot 'a' on purpose: the new minute and the late minute are already
    # in the partition, so this point can only exercise the revision path. The
    # result must show that explicitly (unchanged watermarks are expected here).
    s2_write = write_three(store, day, 2.22, dict(
        new_min=slots['a'][0], rev_min=slots['a'][1], late_min=slots['a'][2]), next(stamp_iter))
    s2_write['expected'] = dict(new_minute_skipped=True, late_minute_skipped=True,
                                revision_must_apply=True,
                                note='复用 S1 槽位：新增/迟到分钟应被忽略，修订必须生效')
    # Pre-switch reconciliation must find the index already caught up, so re-run
    # the (idempotent) shadow on the S1-written partition first.
    report['points']['S2'] = dict(reconcile=migrate_locked('shadow'),
                                  write_before_switch=s2_write)
    cutover = migrate_locked('cutover')
    idx = PartitionIndex(work, day)
    s3_write = write_three(store, day, 3.33, dict(
        new_min=slots['b'][0], rev_min=slots['b'][1], late_min=None), next(stamp_iter))
    report['points']['S2']['write_after_switch'] = s3_write
    report['index_states'].append(index_state('after_cutover'))
    report.setdefault('probes', []).append(dict(legacy=legacy_state('after_cutover'),
                                              snapshot=snapshot_probe('after_cutover')))
    if cutover['code']:
        report.setdefault('migration_errors', []).append(dict(point='S2', step='cutover',
                                                              out=cutover['out'], err=cutover['err']))
    report['points']['S2'].update(write_before_switch=s2_write, cutover=cutover,
                                  switched_after=idx.switched(), write_after_switch=s3_write)
    report['verifications']['after_cutover'] = migrate_locked('verify')
    after_cut_recon = dict(
        index_partitions=len(idx.all_partitions()),
        legacy_rows=dict((c + '-' + f, idx.get(c, f)['data_fingerprint'] is not None)
                         for c, f in [(CODE, FREQ)]))
    report['verifications']['after_cutover_index'] = after_cut_recon

    # ---- Interruptions: two resume points under the same task identity -----
    # Deliberately re-cut the legacy file down to one bar: the resume points must
    # be re-established against a short baseline, otherwise the watermark fence
    # (correctly) drops the replays and the check proves nothing.
    istore = ParquetStore(work)
    iidx = PartitionIndex(work, day)
    incode = None
    if iidx.path.is_file():
        # Partitions already in the index are advanced to the day close, so their
        # replays are fenced out and the scenario proves nothing. Same rule as the
        # gap block: pick a symbol the index has never recorded.
        free = [f'002{i:03d}' for i in range(1, 999)
                if (f'002{i:03d}', FREQ) not in _indexed_keys(work, day)]
        incode = free[0]
        ipath = istore._path(incode, day, FREQ)
        template = next((p for p in sorted((work / f'date={day}').glob(f'*-{FREQ}.parquet'))
                         if p.stat().st_size > 0), None)
        with _write_lock(ipath.with_suffix('.lock')):
            import shutil as _shutil
            if template is not None:
                _shutil.copy2(template, ipath)
            keep, keep_quality = _read_file(ipath)
            first = sorted(keep, key=lambda r: r['time'])[:1]
            keep_quality = dict(keep_quality, status='partial', missing_times=[],
                                observed_at=at(day, '09:35', 30))
            _replace(ipath, first, keep_quality)
        # Index the fresh partition first: on a migrated day the index owns the
        # watermark, so without a record the replay below is a plain legacy write
        # and the release-version checks would be vacuous.
        istore.upsert(batch(day, [row(day, '09:35', 20.0, code=incode)], at(day, '09:36'),
                            code=incode))
        reregister = migrate_locked('shadow')
        baseline_state = PartitionIndex(work, day).get(incode, FREQ)
        # Interruption A: data published, watermark NOT committed (simulate by
        # never letting the store finish its index commit -> write then reset).
        path = istore._path(incode, day, FREQ)
        with _write_lock(path.with_suffix('.lock')):
            current, quality = _read_file(path)
            current.append(row(day, '09:40', 20.1, code=incode))
            from app.chart_feed.store import _replace
            _replace(path, current, quality)
        resumed_a = istore.upsert(batch(day, [row(day, '09:40', 20.1, code=incode)],
                                        at(day, '09:41'), code=incode))
        state_a = PartitionIndex(work, day).get(incode, FREQ)
        # Interruption B: watermark committed, task never returned.
        istore.upsert(batch(day, [row(day, '09:45', 20.2, code=incode)], at(day, '09:46'),
                            code=incode))
        state_b = PartitionIndex(work, day).get(incode, FREQ)
        resumed_b = ParquetStore(work).upsert(
            batch(day, [row(day, '09:45', 20.2, code=incode)], at(day, '09:46'), code=incode))
        state_b2 = PartitionIndex(work, day).get(incode, FREQ)
        rows_i, quality_i = read_rows(istore, day, incode)
        live_i = by_time(rows_i)
        # Same task identity resumed: content, counts and watermark must all agree
        # with a clean uninterrupted write (the tags are the write's own values).
        report['interruptions'] = dict(
            code=incode,
            reregister=dict(code=reregister['code'],
                            indexed=baseline_state is not None,
                            out=(reregister.get('out') or '').strip().splitlines()[-1:] or None),
            baseline=dict(release=baseline_state['release_version'] if baseline_state else None,
                          row_count=baseline_state['row_count'] if baseline_state else None,
                          max_seen_at=baseline_state['max_seen_at'] if baseline_state else None),
            a_resumed_changes=resumed_a,
            a_release=state_a['release_version'] if state_a else None,
            a_row_count=state_a['row_count'] if state_a else None,
            a_max_seen=state_a['max_seen_at'] if state_a else None,
            a_content_ok=(abs(live_i.get('09:40', {}).get('close', 0) - 20.1) < 1e-9),
            b_resumed_changes=resumed_b,
            b_release_before=state_b['release_version'] if state_b else None,
            b_release_after=state_b2['release_version'] if state_b2 else None,
            b_row_count=state_b2['row_count'] if state_b2 else None,
            b_max_seen=state_b2['max_seen_at'] if state_b2 else None,
            b_content_ok=(abs(live_i.get('09:45', {}).get('close', 0) - 20.2) < 1e-9),
            idempotent=(state_b2['release_version'] == state_b['release_version']
                        if state_b and state_b2 else None),
            rows=[r['time'][11:16] for r in sorted(rows_i, key=lambda r: r['time'])],
            closes={t: live_i[t]['close'] for t in sorted(live_i)},
            quality_observed_at=quality_i.get('observed_at'),
            no_duplicate_minutes=(len(rows_i) == len(live_i)),
            note='对照组：不中断直接写同一批，行数与水位必须一致')

    # ---- S3: rollback is syncing index -> legacy ---------------------------
    rollback = migrate_locked('rollback')
    idx_after = PartitionIndex(work, day)
    # Reconcile right after the rollback, before any further write: the rollback
    # must leave the index agreeing with the legacy layout it just synced to.
    rollback_verify = migrate_locked('verify')
    s3_write = write_three(store, day, 4.44, dict(
        new_min=slots['c'][0], rev_min=slots['c'][1], late_min=None), next(stamp_iter))
    s3_recon = dict(rollback=rollback, switched_after=idx_after.switched(), write=s3_write,
                    verify_after_rollback=rollback_verify)
    report['index_states'].append(index_state('after_rollback'))
    report['points']['S3'] = s3_recon
    rows_after, quality_after = read_rows(store, day)
    for label, entry in (('S1', report['points'].get('S1', {})),
                         ('S2', report['points'].get('S2', {})),
                         ('S3', report['points'].get('S3', {}))):
        for key, step in list(entry.items()):
            if isinstance(step, dict) and step.get('command') and step.get('code'):
                report.setdefault('migration_errors', []).append(
                    dict(point=label, step=key, out=step.get('out'), err=step.get('err')))
    report['verifications']['after_rollback'] = dict(
        rows=len(rows_after), observed_at=quality_after.get('observed_at'),
        index_switched=idx_after.switched(),
        index_rows=len(idx_after.all_partitions()),
        # Price tags are the ground truth: write_three stamps each batch with the
        # minute it carries, so check the tags that must still be visible after
        # rollback instead of the plan slots.
        tag_visible=dict((f'{tag:.2f}', any(abs(r['close'] - tag) < 1e-9
                                            for r in rows_after))
                         for tag in (1.11, 2.22, 3.33, 4.44)),
        s3_changes=s3_recon['write']['changes'],
        rollback_reconcile=dict(code=rollback_verify['code'],
                                reconciled_before_s3_write=not rollback_verify['code']),
        # After the S3 write the day is unmigrated again, so legacy is the only
        # writer and the index is deliberately stale — by design, not a defect.
        note='回滚后先对账（必须0差异），S3写入后再对账的差异属预期')

    # ---- Gap scenario: two grid minutes present, the one between missing -----
    gap_day = day
    gstore = ParquetStore(work)
    # The partition must be one the index has no record for. On a migrated day the
    # index owns the watermark: a 48-bar file is recorded as advanced to 15:00, so
    # truncating it on disk cannot reopen 10:00 — the fence correctly drops the
    # write and the scenario would be testing the fence, not the gap accounting.
    known = _indexed_keys(work, gap_day)
    template = next((p for p in sorted((work / f'date={gap_day}').glob(f'*-{FREQ}.parquet'))
                     if p.stat().st_size > 0), None)
    for i in range(1, 900):
        candidate = f'600{i:03d}'
        if (candidate, FREQ) not in known:
            gcode = candidate
            break
    else:
        raise SystemExit('找不到未被索引记录的空闲代码用于缺口场景')
    gpath = gstore._path(gcode, gap_day, FREQ)
    with _write_lock(gpath.with_suffix('.lock')):
        if gpath.exists():
            gpath.unlink()
        if template is not None:
            import shutil as _shutil
            _shutil.copy2(template, gpath)
            # Truncate to the open so 10:00/10:02 land as ordinary new slots.
            g_rows, g_quality = _read_file(gpath)
            g_keep = [r for r in g_rows if r['time'][11:16] <= '09:35']  # open only
            if not g_keep:
                g_keep = sorted(g_rows, key=lambda r: r['time'])[:1]
            g_quality = dict(g_quality, status='partial', missing_times=[],
                             observed_at=at(gap_day, '09:35', 30))
            _replace(gpath, g_keep, g_quality)
    gap_writes = []
    # 5m grid is 09:35,09:40,...: 09:50 is written, 09:45 is never sent, 09:55
    # arrives right after. Off-grid minutes such as 10:02 are rejected as
    # off_grid_or_wrong_symbol, which would test the grid rather than the gap.
    for hm, price in (('09:50', 9.5), ('09:55', 9.6)):
        before, _ = read_rows(gstore, gap_day, gcode)
        changes = gstore.upsert(batch(gap_day, [row(gap_day, hm, price, code=gcode)],
                                      at(gap_day, hm, 30), code=gcode))
        after_w, _ = read_rows(gstore, gap_day, gcode)
        gap_writes.append(dict(minute=hm, changes=changes, rows_before=len(before),
                               rows_after=len(after_w)))
    gidx = PartitionIndex(work, gap_day)
    record = gidx.get(gcode, FREQ) if gidx.path.is_file() else None
    gap_rows, gap_quality = read_rows(gstore, gap_day, gcode)
    gt = sorted(by_time(gap_rows))
    slot_gap = [t for t in gt if '09:35' <= t <= '10:05']
    report['gaps'] = dict(code=gcode, written=['09:50', '09:55'], omitted='09:45',
                          writes=gap_writes,
                          present_after=slot_gap,
                          max_time=gt[-1] if gt else None,
                          quality_missing=gap_quality.get('missing_times'),
                          quality_status=gap_quality.get('status'),
                          observed_at=gap_quality.get('observed_at'),
                          index_missing=json.loads(record['missing_times']) if record else None,
                          verified_through=record.get('verified_through') if record else None,
                          note='09:55 已到、09:45 未到：缺口必须留空而不是合成填充')

    report['finished_at'] = datetime.now(SH).isoformat()
    out = Path('/tmp/guanmai-accept') / f'edge-{day}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    print(json.dumps(dict(report_path=str(out),
                          S1=report['points'].get('S1', {}).get('switched'),
                          cutover_code=cutover['code'],
                          switched=report['points']['S2'].get('switched_after'),
                          rollback_code=rollback['code'],
                          switched_after_rollback=idx_after.switched(),
                          baseline_rows=report['baseline']['rows'],
                          gap=report['gaps'].get('times'),
                          interruptions=bool(report['interruptions'])),
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
