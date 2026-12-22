"""Read-only S3/S5 evidence. No account, decision or collection dependency."""
from collections import defaultdict
import csv
import io
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

SH = ZoneInfo('Asia/Shanghai')
MINUTE = timedelta(minutes=1)
CHECKS = ('a', 'b', 'c', 'd', 'e')


def instant(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), SH)


def slots(day):
    return [start + i * MINUTE for start in (instant(day, 9, 30), instant(day, 13)) for i in range(120)]


def completed(points):
    stamps = sorted({r[0] for r in points})
    return len(stamps) >= 2 and (stamps[-1] - stamps[0]).total_seconds() >= 180


def candidate_buckets(day, cutoff, samples, *, audit_at=None):
    """Timestamp audit, not bars used by the strategy. Native minutes carry END labels.

    One vote per real source-minute slot, native preferred. For each reporting cutoff
    keep the latest revision then the latest quote; never use hindsight for on-time.
    """
    audit_at = audit_at or cutoff
    times = slots(day)
    index = {t: i for i, t in enumerate(times)}
    buckets = defaultdict(list)
    for stamp, arrival, source in samples:
        if arrival > audit_at or stamp > arrival:
            continue
        minute = stamp.replace(second=0, microsecond=0)
        if source != 'market_snapshot_all':
            minute -= MINUTE
        if minute in index:
            buckets[index[minute] // 5].append((minute, stamp, arrival, source))

    def choose(rows, until):
        selected = {}
        for minute, stamp, arrival, source in rows:
            if arrival <= until:
                point = (stamp, arrival, source)
                key = (source != 'market_snapshot_all', stamp, arrival)
                if minute not in selected or key > selected[minute][0]:
                    selected[minute] = (key, point)
        return [v[1] for _, v in sorted(selected.items())]

    counts = dict(complete=0, forming=0, missing=0, late_only_complete=0,
                  complete_by_cutoff=0, complete_after_cutoff_same_day=0, complete_only_later_day=0)
    same_day_end = min(audit_at, instant(day + timedelta(days=1), 0) - timedelta(microseconds=1))
    evidence = []
    for i in range(48):
        start = times[5 * i]
        end = start + 5 * MINUTE
        if end > cutoff:
            continue
        rows = buckets[i]
        timely = choose(rows, end)
        by_cutoff = choose(rows, cutoff)
        same_day = choose(rows, same_day_end)
        retrospective = choose(rows, audit_at)
        state = 'complete' if completed(timely) else 'forming' if timely else 'missing'
        late = state != 'complete' and completed(retrospective)
        counts[state] += 1
        counts['late_only_complete'] += int(late)
        at_cutoff = completed(by_cutoff)
        by_midnight = completed(same_day)
        counts['complete_by_cutoff'] += int(at_cutoff)
        counts['complete_after_cutoff_same_day'] += int(not at_cutoff and by_midnight)
        counts['complete_only_later_day'] += int(not by_midnight and completed(retrospective))
        def serialize(points):
            return [[stamp.isoformat(), arrival.isoformat(), source] for stamp, arrival, source in points]
        evidence.append(dict(start=start.strftime('%H:%M'), state=state, late_only_complete=late,
                             points=serialize(timely), later_points=serialize(retrospective) if late else [],
                             complete_by_cutoff=at_cutoff, cutoff_points=serialize(by_cutoff),
                             complete_after_cutoff_same_day=not at_cutoff and by_midnight,
                             complete_only_later_day=not by_midnight and completed(retrospective)))
    observed = {minute for minute, stamp, arrival, source in (r for v in buckets.values() for r in v)
                if minute in index and arrival <= min(cutoff, minute + MINUTE)}
    three_counts = [sum(m in observed for m in times[i:i+3]) for i in range(0,240,3)
                    if times[i+2] + MINUTE <= cutoff]
    return {**counts, 'buckets': evidence, 'preview_3m': {'elapsed_windows': len(three_counts),
            'with_any': sum(n>0 for n in three_counts), 'with_all_three': sum(n==3 for n in three_counts)}}


def minute_checks(rows, universe_size, sealed, receipts):
    # The receipt clock and the exchange-source clock answer different questions.
    # Older normalized rows with a genuine observed_at remain valid arrival evidence.
    absent = [r['minute'] for r in rows if not (r['stored'] or r.get('carried') or r.get('backfill'))]
    wide = sum(r['stored'] >= 5000 for r in rows)
    complete_session = bool(sealed and len(rows) == 240 and universe_size)
    return ({'pass': complete_session and len(absent) <= 2, 'with_rows': len(rows)-len(absent),
             'missing': len(absent), 'denominator': 240, 'missing_minutes': absent,
             'source_minutes_with_rows': sum(bool(r['stored']) for r in rows),
             'fill_only_minutes': sum(not r['stored'] and bool(r.get('carried') or r.get('backfill')) for r in rows),
             'receipt_minutes_with_repeats': sum(bool(r['repeat_rows']) for r in rows),
             'receipt_minutes_only_repeats': sum(bool(r['repeat_rows']) and not r['receipt_new_rows']
                                                and not r['canonical_observed'] for r in rows),
             'repeat_rows': sum(r['repeat_rows'] for r in rows)},
            {'pass': complete_session and wide >= 228, 'minutes_5000': wide, 'denominator': 240,
             'pct_full_day': round(wide / 240 * 100, 2), 'universe': universe_size,
             'raw_receipts': receipts, 'max_fresh': max((r['stored'] for r in rows), default=0)})


def check_drill(day, payload):
    if not isinstance(payload, dict) or payload.get('day') != day.isoformat():
        return {'pass': False, 'source': None, 'reason': '无同日断流演练回执'}
    checks = payload.get('checks') or {}
    required = ('page_nonblank', 'banner_and_lag', 'cooldown_calls_le_1', 'recovery_60s_4500')
    def between(name, lo, hi=float('inf')):
        value = payload.get(name)
        return type(value) in (int, float) and lo <= value <= hi
    covered = (all(checks.get(k) is True for k in required) and
               between('cooldown_window_seconds', 180) and between('upstream_calls_during_cooldown', 0, 0)
               and between('recovery_seconds', 0, 60) and between('recovery_fresh_n', 4500))
    live = payload.get('recovery_source') == 'live_provider' and payload.get('remote_recovery_verified') is True
    return {'pass': covered and live, 'source': payload.get('recovery_source'), 'checks': checks,
            'reason': '实盘恢复已核验' if covered and live else '演练未完整验证真实上游恢复',
            **{k: payload.get(k) for k in ('cooldown_window_seconds', 'upstream_calls_during_cooldown',
                                           'recovery_seconds', 'recovery_fresh_n', 'remote_recovery_verified')}}


def gate_path(day):
    root = Path(os.environ.get('GUANMAI_GATE_ROOT', Path.home() / '.local/share/guanmai/warehouse/data_quality_gate'))
    return root / (day.isoformat() + '.json')


GATE_TITLES = {'a': '有行分钟（含 repeat 填充）', 'a2': '源时间推进', 'b': '候选完整桶', 'c': '真实全市场覆盖',
               'd': '断流恢复', 'e': '日线及候选视图'}


def buildGateRows(days):
    """The same cells go to the HTTP response, the inspection table and the CSV."""
    rows = []
    for day in days:
        checks = day['checks']
        cells = []
        for key, title in GATE_TITLES.items():
            if key not in checks:
                continue
            metric = checks[key]
            verdict = 'N/A' if metric.get('pass') is None else 'PASS' if metric['pass'] else 'FAIL'
            def ratio(num, den):
                return f"{metric.get(num, '待核')}/{metric.get(den, '待核')}"
            if key == 'a':
                value = ratio('with_rows', 'denominator')
                if metric.get('fill_only_minutes') is not None:
                    value += f"（填充 {metric['fill_only_minutes']}/{metric['denominator']}）"
                detail = f"缺 {metric.get('missing', '待核')} 分钟，源分钟有行 {metric.get('source_minutes_with_rows','待核')}；收件含重复报价的分钟 {metric.get('receipt_minutes_with_repeats','待核')}"
            elif key == 'a2':
                value = ratio('new_minutes', 'denominator')
                detail = 'source_at 落在当分钟，全天至少 120 分钟'
            elif key == 'b':
                value = ratio('passing_codes', 'denominator')
                detail = f"每只至少 46/48 桶，最低 {metric.get('min_complete')} 桶，最高 {metric.get('max_complete')} 桶"
                detail += (f"；桶结束已收 {metric.get('complete_at_bucket_end','待核')}，当日截止已收 {metric.get('complete_by_cutoff','待核')}，"
                           f"截止后当日补足 {metric.get('complete_after_cutoff_same_day','待核')}，跨日补足 {metric.get('complete_only_later_day','待核')}")
            elif key == 'c':
                value = ratio('minutes_5000', 'denominator')
                detail = "排除 repeat / backfill；每分钟至少 5000 只不同股票的真实入仓报价（quality=ok），全天至少 228 分钟"
            elif key == 'd':
                value = ('仅原包回放' if metric.get('source') == 'recorded_provider_packet' else metric.get('reason') or '缺少演练回执')
                detail = metric.get('source') or value
            else:
                value = '全市场 ' + ratio('daily_verified', 'denominator') + ' · 候选视图 ' + ratio('verified_views', 'candidate_views_tested')
                detail = f"核验日期 {metric.get('target', day['day'])}，两项均完整才通过"
            if verdict == 'N/A':
                value, detail = 'N/A', metric.get('reason', '无同期记录')
            cells.append(dict(key=key, title=title, value=value, verdict=verdict, detail=detail))
        rows.append(dict(day=day['day'], cells=cells))
    return rows


def gate_csv(rows):
    buf = io.StringIO(newline='')
    writer = csv.writer(buf)
    writer.writerow(['交易日', '指标', '名称', '实测值', '判定', '口径'])
    for row in rows:
        for cell in row['cells']:
            writer.writerow([row['day'], *(cell[k] for k in ('key','title','value','verdict','detail'))])
    return buf.getvalue()


def report_view(day: date):
    path = gate_path(day)
    if path.is_file():
        try:
            body = json.loads(path.read_bytes())
            if body['anchor'] == day.isoformat() and len(body['days']) == 3:
                return {**{k: body[k] for k in ('anchor', 'as_of', 'days', 'passing_days', 'three_days_pass')},
                        'rows': buildGateRows(body['days'])}
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return {'anchor': day.isoformat(), 'as_of': None, 'days': [], 'rows': [], 'passing_days': 0, 'three_days_pass': False}
