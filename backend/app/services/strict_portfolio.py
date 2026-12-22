"""Strict as-of wrapper for portfolio simulation. Original simulate() keeps its
exact fee/position/exit semantics; this layer only decides which candidates and
which label-side bars are visible at each real decision instant, and refuses runs
whose evidence cannot be proven. Post-hoc research stays available, labelled.

The strict clock is the caller's --as-of decision deadline, never the research
period end: both the event clock (business_time/bar_end) and the knowability
clock (first_available_at) are judged against it. The receipt envelope carries
the same real deadline.
"""
import hashlib
import json
from pathlib import Path

from app.services.portfolio_research import simulate
from app.services.strict_replay import (StrictReplayError, cache_key, parse_asof,
                                        post_hoc, receipt_envelope,
                                        replay_fingerprint, visibility)

VERSION = 'strict-portfolio-v1'


def candidate_decision(candidate, default_hm='09:40'):
    """Every sample needs an explicit decision instant; a training end date is
    not a substitute. Frozen candidates may carry decision_at; otherwise the
    caller must supply the policy clock."""
    if candidate.get('decision_at'):
        return parse_asof(candidate['decision_at'])
    return parse_asof(f"{candidate['day']}T{default_hm}:00+08:00")


def label_records(bars, code):
    """Daily bars as revisable records. A daily candle's business time is its
    close; receipt evidence for ZIP-only archives is archive_mtime."""
    out = []
    for day, bar in sorted(bars.get(code, {}).items()):
        out.append(dict(code=code, business_time=f'{day}T15:00:00+08:00',
                        bar_end=f'{day}T15:00:00+08:00', day=day, bar=bar,
                        first_available_at=bar.get('first_available_at'),
                        origin=bar.get('origin', 'netdisk_zip'),
                        revision=bar.get('revision')))
    return out


def strict_simulate(candidates, bars, calendar, start, end, hold, slip=.001,
                    exit_rule=None, *, decision_hm='09:40', as_of=None,
                    data_version=None, feature_version=VERSION,
                    universe_version=None, bars_receipts=None):
    """as_of: the real decision deadline (required). Every candidate decision
    instant and every label bar must be proven visible at or before it; a
    research-period end date is never a substitute.
    bars_receipts: {code: {day: {'first_available_at','origin','revision'}}}.
    Without trusted receipts for the label window the run is refused with
    reasons — never silently downgraded to 'latest'."""
    if as_of is None:
        raise ValueError('strict_simulate 必须提供真实决策截止时间 as_of（研究期末不可替代）')
    deadline = parse_asof(as_of)
    decisions = {id(c): candidate_decision(c, decision_hm) for c in candidates}
    receipts = bars_receipts or {}
    rejected = []
    visible_candidates = []
    for c in candidates:
        if not (start <= c['day'] <= end):
            continue
        at = decisions[id(c)]
        if at > deadline:
            rejected.append(dict(code=c['code'], day=c['day'], kind='candidate',
                                 reason='候选决策时点晚于真实决策截止时间'))
            continue
        record = dict(code=c['code'], business_time=at.isoformat(),
                      first_available_at=c.get('signal_received_at') or c.get('decision_at'),
                      origin=c.get('signal_origin', 'liangmai'),
                      revision=c.get('revision'))
        verdict = visibility(record, at, interval_minutes=0, require_business_end=False)
        if not verdict['visible']:
            rejected.append(dict(code=c['code'], day=c['day'], kind='candidate',
                                 reason=verdict['reason']))
            continue
        visible_candidates.append(c)
    # Label-side bars: every day a held position can actually be marked on or
    # exit must be proven visible by the real decision deadline. A deferred
    # exit cannot cross the deadline: days past as_of are never executed, so
    # they need no (and must not silently use) future label evidence.
    days = [d for d in calendar if start <= d <= end]
    exec_days = [d for d in days if parse_asof(f'{d}T15:00:00+08:00') <= deadline]
    label_days = {}
    for c in visible_candidates:
        if c['day'] not in days:
            continue
        ix = days.index(c['day'])
        # simulate() marks/exits on days[ix .. ix+hold], clipped to the
        # execution boundary; segment-boundary candidates never enter.
        if ix + hold >= len(days):
            continue
        window = [d for d in days[ix:ix + hold + 1] if d in exec_days]
        if not window:
            continue
        label_days.setdefault(c['code'], set()).update(window)
    # Knowledge boundary: a day is executable only with a trusted receipt
    # proven visible at the deadline. Missing/late receipts for an in-window
    # day refuse the run (never silently downgrade); days past the event
    # boundary need no receipt and can never be executed anyway.
    known_days = {}
    for code in sorted(label_days):
        for day in sorted(label_days[code]):
            receipt = receipts.get(code, {}).get(day)
            record = dict(code=code, business_time=f'{day}T15:00:00+08:00',
                          bar_end=f'{day}T15:00:00+08:00',
                          first_available_at=(receipt or {}).get('first_available_at'),
                          origin=(receipt or {}).get('origin', 'netdisk_zip'),
                          revision=(receipt or {}).get('revision'))
            verdict = visibility(record, deadline, interval_minutes=0)
            if not verdict['visible']:
                rejected.append(dict(code=code, day=day, kind='label_bar',
                                     reason=verdict['reason']))
            else:
                known_days.setdefault(day, set()).add(code)
    if rejected:
        raise StrictReplayError(rejected)
    # Deferred exits may land after the nominal due day. Every executable day
    # with a trusted receipt visible at the deadline is known for that code;
    # days without one stay unexecutable (position deferred, never marked
    # from an unreceived or future bar).
    for code in sorted(label_days):
        for day in exec_days:
            if code in known_days.get(day, ()):
                continue
            receipt = receipts.get(code, {}).get(day)
            record = dict(code=code, business_time=f'{day}T15:00:00+08:00',
                          bar_end=f'{day}T15:00:00+08:00',
                          first_available_at=(receipt or {}).get('first_available_at'),
                          origin=(receipt or {}).get('origin', 'netdisk_zip'),
                          revision=(receipt or {}).get('revision'))
            if visibility(record, deadline, interval_minutes=0)['visible']:
                known_days.setdefault(day, set()).add(code)
    result = simulate(visible_candidates, bars, calendar, start, end, hold, slip, exit_rule,
                      as_of=deadline, known_days=known_days)
    dv = data_version or hashlib.sha256(json.dumps(
        {c: sorted(bars.get(c, {})) for c in sorted({x['code'] for x in candidates})},
        sort_keys=True).encode()).hexdigest()[:16]
    envelope = receipt_envelope(
        data_version=dv, as_of=deadline.isoformat(), feature_version=feature_version,
        universe_version=universe_version or hashlib.sha256(json.dumps(
            sorted((c['day'], c['code']) for c in candidates)).encode()).hexdigest()[:16],
        records=[dict(code=c['code'], day=c['day'], score=c.get('score')) for c in visible_candidates])
    envelope['cache_key'] = cache_key(namespace='strict_replay', data_version=dv,
                                      as_of=deadline.isoformat(),
                                      feature_version=feature_version,
                                      universe_version=envelope['universe_version'],
                                      extra=dict(hold=hold, slip=slip, exit_rule=exit_rule))
    return dict(result, strict_receipt=envelope)


def post_hoc_simulate(candidates, bars, calendar, start, end, hold, slip=.001,
                      exit_rule=None, *, origin='netdisk_zip'):
    """Final-archive research. Reads everything, labels the evidence grade, and
    is explicitly not strict trading evidence."""
    result = simulate(candidates, bars, calendar, start, end, hold, slip, exit_rule)
    labelled = post_hoc([dict(code=c['code'], business_time=f"{c['day']}T15:00:00+08:00",
                              first_available_at=c.get('first_available_at'), origin=origin)
                         for c in candidates])
    return dict(result, view='post_hoc', strict_eligible=False,
                evidence_kinds=sorted({r['evidence_kind'] for r in labelled}))