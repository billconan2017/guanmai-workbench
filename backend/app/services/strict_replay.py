"""Strict as-of visibility for training and replay; never substitutes 'latest'.

Every candidate record must carry an explicit decision instant. A record is
visible at that instant only when its business time has already ended AND its
first trusted receipt time has passed. Receipt evidence is graded: a real
receive stamp ('receipt'), an archive mtime ('archive_mtime') or missing.
Strict replay refuses insufficient evidence with a reason; post-hoc research
may still read the final archive, explicitly labelled.
"""
from datetime import datetime, timedelta
import hashlib
import json

from app.services.data_evidence import SH, quote_time

KINDS = ('receipt', 'archive_mtime', 'import_time', 'missing')
VERSION = 'strict-replay-v1'


def parse_asof(value):
    at = quote_time(value)
    if at is None:
        raise ValueError('as_of 必须是完整的决策时点')
    return at


def classify_receipt(observed_at, origin=None, kind=None):
    """(first_trusted_available_at, evidence_kind). Never invents a receive time.

    netdisk_zip / local_unadjusted_zip revisions are archive member mtimes.
    An explicit import_time label stays import_time (today's import is not a
    historical receipt). Missing stays missing.
    """
    if kind in KINDS:
        graded = kind
    elif origin in ('netdisk_zip', 'local_unadjusted_zip', 'local_zip'):
        graded = 'archive_mtime'
    elif origin in ('pg_evidence', 'liangmai', 'collector', 'datahub'):
        graded = 'receipt'
    else:
        graded = 'receipt' if observed_at else 'missing'
    at = quote_time(observed_at) if observed_at else None
    if at is None:
        graded = 'missing'
    return (at.isoformat() if at else None), graded


def bar_ended(business_time, asof, interval_minutes=1):
    """The candle must have completed before the decision instant."""
    end = quote_time(business_time)
    if end is None:
        return False
    return end + timedelta(minutes=interval_minutes) <= parse_asof(asof)


def visibility(record, asof, *, interval_minutes=1, require_business_end=True):
    """Decide one revisable record at one decision instant.

    record keys: business_time (业务时点), first_available_at (首次可信可用时间),
    evidence_kind / origin, revision (修订标识, optional), bar_end (optional
    explicit candle end for labels like 09:25 auction prints).
    Returns {'visible': bool, 'reason': str|None, ...echo of the three clocks}.
    """
    at = parse_asof(asof)
    business = quote_time(record.get('business_time'))
    available, kind = classify_receipt(record.get('first_available_at'),
                                       record.get('origin'), record.get('evidence_kind'))
    first = quote_time(available) if available else None
    out = dict(business_time=business.isoformat() if business else None,
               first_available_at=available, evidence_kind=kind,
               revision=record.get('revision'))
    if business is None:
        return dict(out, visible=False, reason='缺少业务时点')
    end = quote_time(record.get('bar_end')) if record.get('bar_end') else None
    if require_business_end:
        finished = (end or business + timedelta(minutes=interval_minutes)) <= at
        if not finished:
            return dict(out, visible=False, reason='K线尚未结束')
    if kind != 'receipt' or first is None:
        return dict(out, visible=False, reason=f'证据不足:{kind}')
    if first > at:
        return dict(out, visible=False, reason='首次可信收件时间晚于决策时点')
    return dict(out, visible=True, reason=None)


def visible_versions(records, asof, *, business_key=('code', 'business_time'),
                     interval_minutes=1, require_business_end=True):
    """Filter to versions visible at asof, then pick the latest visible revision
    per business key (by first_available_at, then revision id). Later revisions
    can never change an earlier replay."""
    at = parse_asof(asof)
    chosen = {}
    for record in records:
        verdict = visibility(record, at, interval_minutes=interval_minutes,
                             require_business_end=require_business_end)
        if not verdict['visible']:
            continue
        key = tuple(record.get(k) for k in business_key)
        rank = (verdict['first_available_at'], str(record.get('revision') or ''))
        if key not in chosen or rank > chosen[key][0]:
            chosen[key] = (rank, record, verdict)
    return [dict(record, visibility=verdict) for _, record, verdict in chosen.values()]


def require_visible(records, asof, **kw):
    """Strict entry point: raise with per-record reasons instead of falling
    back to the latest revision."""
    at = parse_asof(asof)
    rejected = []
    for record in records:
        verdict = visibility(record, at, **kw)
        if not verdict['visible']:
            rejected.append(dict(code=record.get('code'),
                                 business_time=verdict['business_time'],
                                 revision=record.get('revision'), reason=verdict['reason']))
    if rejected:
        raise StrictReplayError(rejected)
    return visible_versions(records, at, **kw)


class StrictReplayError(ValueError):
    def __init__(self, rejected):
        self.rejected = rejected
        super().__init__('严格回放证据不足: ' + json.dumps(rejected, ensure_ascii=False))


def post_hoc(records, asof=None, *, interval_minutes=1):
    """Final-archive research view. Readable regardless of receipt grade, but
    every row keeps its origin label and both clocks; never usable as strict
    trading evidence."""
    out = []
    for record in records:
        available, kind = classify_receipt(record.get('first_available_at'),
                                           record.get('origin'), record.get('evidence_kind'))
        out.append(dict(record, first_available_at=available, evidence_kind=kind,
                        view='post_hoc', strict_eligible=(kind == 'receipt')))
    return out


def replay_fingerprint(*, data_version, strategy_version, decisions, records, extra=None):
    """Deterministic input fingerprint: same data version + strategy version +
    decision instants + record identities => same digest, regardless of later
    revisions or wall-clock time."""
    body = dict(version=VERSION, data_version=data_version,
                strategy_version=strategy_version,
                decisions=sorted(decisions),
                records=sorted(json.dumps(r, ensure_ascii=False, sort_keys=True,
                                          default=str) for r in records),
                extra=extra or {})
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                     default=str).encode()).hexdigest()


def cache_key(*, namespace, data_version, as_of, adjustment='native_unadjusted',
              feature_version, universe_version, extra=None):
    """Strict replay and latest-chart caches must use different namespaces.
    The key pins data version, decision instant, adjustment basis, feature and
    universe versions."""
    if namespace not in ('strict_replay', 'latest_chart', 'post_hoc'):
        raise ValueError('未知缓存口径')
    body = dict(namespace=namespace, data_version=data_version,
                as_of=parse_asof(as_of).isoformat(), adjustment=adjustment,
                feature_version=feature_version, universe_version=universe_version,
                extra=extra or {})
    digest = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                       default=str).encode()).hexdigest()
    return f'{namespace}/{digest}'


def receipt_envelope(*, data_version, as_of, adjustment='native_unadjusted',
                     feature_version, universe_version, records, reasons=()):
    """Result receipt shipped with every strict-replay output."""
    return dict(version=VERSION, data_version=data_version,
                as_of=parse_asof(as_of).isoformat(), adjustment=adjustment,
                feature_version=feature_version, universe_version=universe_version,
                input_fingerprint=replay_fingerprint(
                    data_version=data_version, strategy_version=feature_version,
                    decisions=[parse_asof(as_of).isoformat()], records=records),
                visible_count=len(records), rejected=list(reasons))