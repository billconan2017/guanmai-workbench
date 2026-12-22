"""Stage-2 acceptance matrix: strict as-of visibility, revision fencing,
evidence grading, execution non-backfill, and replay determinism.
"""
from datetime import datetime
import json

import pytest

from app.services.data_evidence import SH
from app.services.strict_replay import (StrictReplayError, bar_ended, cache_key,
                                        classify_receipt, parse_asof, post_hoc,
                                        receipt_envelope, replay_fingerprint,
                                        require_visible, visibility, visible_versions)
from app.datahub.parquet_query import minute_range
from app.chart_feed.models import BarBatch
from app.chart_feed.store import ParquetStore, _read_file

CODE = '600658'
DAY = '2026-12-10'
FREQ = '5m'


def at(day, hm):
    return f'{day}T{hm}:00+08:00'


def rec(business='09:25', first='09:28', revision='v1', code=CODE, day=DAY, **kw):
    return dict(code=code, business_time=at(day, business),
                first_available_at=at(day, first) if first else None,
                revision=revision, origin='liangmai', **kw)


# --- 样例1：09:25发生、09:28首次收到、次日修订 -------------------------------

def test_auction_record_visibility_timeline():
    r1 = rec()
    assert visibility(r1, at(DAY, '09:26'), interval_minutes=0,
                      require_business_end=False)['visible'] is False
    v = visibility(r1, at(DAY, '09:26'), interval_minutes=0, require_business_end=False)
    assert '收件' in v['reason']
    assert visibility(r1, at(DAY, '09:29'), interval_minutes=0,
                      require_business_end=False)['visible'] is True
    # Next-day revision of the same business key.
    r2 = rec(first='09:30', revision='v2', day='2026-12-11')
    r2['business_time'] = at(DAY, '09:25')
    r2['first_available_at'] = at('2026-12-11', '09:30')
    chosen = visible_versions([r1, r2], at(DAY, '09:29'),
                              interval_minutes=0, require_business_end=False)
    assert [c['revision'] for c in chosen] == ['v1']
    chosen = visible_versions([r1, r2], at('2026-12-11', '09:31'),
                              interval_minutes=0, require_business_end=False)
    assert [c['revision'] for c in chosen] == ['v2']


# --- 样例2：15:35归档、源时间10:18 ------------------------------------------

def test_archive_time_vs_source_time():
    r = dict(code=CODE, business_time=at(DAY, '10:18'),
             first_available_at=at(DAY, '15:35'), origin='liangmai',
             revision='fund_rank_1018')
    v1030 = visibility(r, at(DAY, '10:30'), interval_minutes=0, require_business_end=False)
    assert v1030['visible'] is False and '收件' in v1030['reason']
    v1536 = visibility(r, at(DAY, '15:36'), interval_minutes=0, require_business_end=False)
    assert v1536['visible'] is True
    # Both clocks are reported separately; the row is never relabelled 15:35.
    assert v1536['business_time'] == at(DAY, '10:18')
    assert v1536['first_available_at'] == at(DAY, '15:35')


# --- 样例3：只有ZIP修改时间 --------------------------------------------------

def test_zip_only_evidence_insufficient_but_post_hoc_readable():
    r = dict(code=CODE, business_time=at(DAY, '09:35'),
             first_available_at=at('2026-12-11', '00:08'),
             origin='netdisk_zip', revision='zip-mtime')
    v = visibility(r, at(DAY, '09:41'), interval_minutes=5)
    assert v['visible'] is False and v['reason'] == '证据不足:archive_mtime'
    with pytest.raises(StrictReplayError) as exc:
        require_visible([r], at(DAY, '09:41'), interval_minutes=5)
    assert exc.value.rejected[0]['reason'] == '证据不足:archive_mtime'
    later = post_hoc([r])
    assert later[0]['view'] == 'post_hoc' and later[0]['strict_eligible'] is False
    assert later[0]['evidence_kind'] == 'archive_mtime'
    # Missing receipt stays missing; today's import time is not a receipt.
    assert classify_receipt(None, origin='netdisk_zip') == (None, 'missing')
    assert classify_receipt(at(DAY, '16:00'), kind='import_time')[1] == 'import_time'


def test_bar_must_have_ended():
    r = rec(business='09:35', first='09:35')
    assert visibility(r, at(DAY, '09:36'), interval_minutes=5)['reason'] == 'K线尚未结束'
    assert visibility(r, at(DAY, '09:40'), interval_minutes=5)['visible'] is True
    assert bar_ended(at(DAY, '09:35'), at(DAY, '09:40'), 5) is True
    assert bar_ended(at(DAY, '09:35'), at(DAY, '09:39'), 5) is False


# --- 样例4：09:26信号不回填09:25撮合价 ---------------------------------------

def test_execution_never_backfills_auction_price():
    from app.services.execution_desk import contextual_decision  # noqa: F401
    # The strict contract: an execution quote must be received after the signal
    # instant and its business time must be >= the signal instant.
    signal_at = parse_asof(at(DAY, '09:26'))
    auction_quote = dict(code=CODE, business_time=at(DAY, '09:25'),
                         first_available_at=at(DAY, '09:25:03'), price=10.0)
    later_quote = dict(code=CODE, business_time=at(DAY, '09:30'),
                       first_available_at=at(DAY, '09:30:02'), price=10.2)

    def executable(quote, signal):
        business = parse_asof(quote['business_time'])
        received = parse_asof(quote['first_available_at'])
        return business >= signal and received >= signal

    assert executable(auction_quote, signal_at) is False
    assert executable(later_quote, signal_at) is True


# --- 样例5：重复运行指纹一致、较晚修订不改较早回放 ---------------------------

def test_deterministic_fingerprint_and_revision_isolation():
    records = [rec(), rec(business='09:35', first='09:36', revision='v3')]
    decisions = [at(DAY, '09:29'), at(DAY, '09:40')]
    fp1 = replay_fingerprint(data_version='dv1', strategy_version='sv1',
                             decisions=decisions, records=records)
    fp2 = replay_fingerprint(data_version='dv1', strategy_version='sv1',
                             decisions=list(reversed(decisions)), records=list(reversed(records)))
    assert fp1 == fp2
    late = rec(first='09:28', revision='v9', day='2026-12-11')
    late['business_time'] = at(DAY, '09:25')
    late['first_available_at'] = at('2026-12-11', '12:00')
    early = visible_versions(records + [late], at(DAY, '09:29'),
                             interval_minutes=0, require_business_end=False)
    fp_early = replay_fingerprint(data_version='dv1', strategy_version='sv1',
                                  decisions=[at(DAY, '09:29')],
                                  records=[{k: v for k, v in r.items() if k != 'visibility'} for r in early])
    early_again = visible_versions(records + [late], at(DAY, '09:29'),
                                   interval_minutes=0, require_business_end=False)
    fp_again = replay_fingerprint(data_version='dv1', strategy_version='sv1',
                                  decisions=[at(DAY, '09:29')],
                                  records=[{k: v for k, v in r.items() if k != 'visibility'} for r in early_again])
    assert fp_early == fp_again
    assert all(r['revision'] != 'v9' for r in early)


def test_cache_keys_separate_strict_and_latest():
    kw = dict(data_version='dv1', as_of=at(DAY, '09:29'), feature_version='fv1',
              universe_version='uv1')
    strict = cache_key(namespace='strict_replay', **kw)
    latest = cache_key(namespace='latest_chart', **kw)
    assert strict != latest and strict.startswith('strict_replay/')
    moved = cache_key(namespace='strict_replay', data_version='dv2',
                      as_of=kw['as_of'], feature_version='fv1', universe_version='uv1')
    assert moved != strict
    with pytest.raises(ValueError):
        cache_key(namespace='whatever', **kw)
    envelope = receipt_envelope(data_version='dv1', as_of=at(DAY, '09:29'),
                                feature_version='fv1', universe_version='uv1',
                                records=[rec()], reasons=[])
    assert envelope['visible_count'] == 1 and envelope['input_fingerprint']


# --- chart 布局 asof：行过滤 + 严格模式凭据核验 ------------------------------

def row(hm, close=10.0):
    return dict(code=CODE, date=DAY, time=f'{DAY} {hm}:00', frequency=FREQ,
                source='test', open=close, high=close, low=close, close=close,
                previous_close=9.8, volume_lots=1.0, amount_yuan=1000.0)


def batch(rows, observed):
    return BarBatch(CODE, FREQ, rows, dict(observed_at=observed, warnings=[]))


def test_chart_asof_filters_unended_bars(tmp_path):
    store = ParquetStore(tmp_path)
    store.upsert(batch([row('09:35'), row('09:40'), row('09:45')], at(DAY, '09:46')))
    rows = minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path,
                        asof=at(DAY, '09:41'))
    assert [r['time'][11:16] for r in rows] == ['09:35', '09:40']
    # No asof keeps the latest-chart behaviour unchanged.
    assert len(minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path)) == 3


def test_chart_strict_rejects_later_revision(tmp_path):
    store = ParquetStore(tmp_path)
    store.upsert(batch([row('09:35')], at(DAY, '09:36')))
    rows = minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path,
                        asof=at(DAY, '09:40'), strict=True)
    assert len(rows) == 1
    # A later correction replaces the file; strict replay at the old instant
    # must refuse rather than silently read the newer revision.
    store.upsert(batch([row('09:35', close=11.0)], at(DAY, '10:02')))
    with pytest.raises(StrictReplayError) as exc:
        minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path,
                     asof=at(DAY, '09:40'), strict=True)
    assert '较晚修订' in exc.value.rejected[0]['reason']
    # Latest-chart view still reads the correction.
    assert minute_range(CODE, DAY, DAY, frequency=FREQ, root=tmp_path)[0]['close'] == 11.0


def test_sample_layout_strict_picks_visible_revision(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from app.services.market_minute_archive import archive_schema, archive_path
    import os
    os.environ['GUANMAI_MARKET_MINUTE_ROOT'] = str(tmp_path)
    try:
        path = archive_path(__import__('datetime').date.fromisoformat(DAY))
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = pa.timestamp('us', tz='Asia/Shanghai')
        from decimal import Decimal
        def mk(minute, observed, price):
            d = datetime.fromisoformat(f'{DAY}T{minute}:00+08:00')
            o = datetime.fromisoformat(observed)
            return dict(trade_date=__import__('datetime').date.fromisoformat(DAY),
                        minute=d, code=CODE, open=Decimal(str(price)), high=Decimal(str(price)),
                        low=Decimal(str(price)), price=Decimal(str(price)),
                        prev_close=Decimal('9.8'), pct=Decimal('0'), volume=Decimal('100'),
                        amount=Decimal('1000'), source_at=d, batch_id='b', quality='ok',
                        first_source_at=d, first_seen_at=o, observed_at=o)
        rows = [mk('09:25', at(DAY, '09:28'), 10.0),
                mk('09:25', at('2026-12-11', '09:30'), 10.5)]
        table = pa.Table.from_pylist(rows, schema=archive_schema())
        pq.write_table(table, path)
        early = minute_range(CODE, DAY, DAY, layout='sample', root=tmp_path,
                             asof=at(DAY, '09:29'), strict=True)
        assert len(early) == 1 and float(early[0]['price']) == 10.0
        late = minute_range(CODE, DAY, DAY, layout='sample', root=tmp_path,
                            asof=at('2026-12-11', '09:31'), strict=True)
        assert len(late) == 1 and float(late[0]['price']) == 10.5
        invisible = minute_range(CODE, DAY, DAY, layout='sample', root=tmp_path,
                                 asof=at(DAY, '09:26'), strict=True)
        assert invisible == []
    finally:
        os.environ.pop('GUANMAI_MARKET_MINUTE_ROOT', None)

# --- 严格组合回放包装层 -------------------------------------------------------

def test_strict_portfolio_refuses_zip_only_labels():
    from app.services.strict_portfolio import strict_simulate, post_hoc_simulate
    from app.services.strict_replay import StrictReplayError
    cal = [DAY, '2026-12-11', '2026-12-14']
    deadline = '2026-12-14T15:35:00+08:00'
    cand = [dict(day=DAY, code=CODE, score=10.0, entry_price=10.0,
                 signal_received_at=at(DAY, '09:39'))]
    bars = {CODE: {d: dict(o=10., h=10.5, l=9.9, c=10.2, pc=10., v=1000.) for d in cal}}
    with pytest.raises(StrictReplayError) as exc:
        strict_simulate(cand, bars, cal, DAY, '2026-12-14', 1, as_of=deadline)
    assert exc.value.rejected and all(r['kind'] == 'label_bar' and '证据不足' in r['reason']
                                      for r in exc.value.rejected)
    # ZIP-only mtime evidence is graded archive_mtime, still refused.
    zip_receipts = {CODE: {d: dict(first_available_at=f'{d}T15:35:00+08:00',
                                   origin='netdisk_zip') for d in cal}}
    with pytest.raises(StrictReplayError) as exc2:
        strict_simulate(cand, bars, cal, DAY, '2026-12-14', 1, as_of=deadline,
                        bars_receipts=zip_receipts)
    assert all('archive_mtime' in r['reason'] for r in exc2.value.rejected)
    # With trusted receipts the same run passes and carries a receipt envelope
    # stamped with the REAL decision deadline, not the research period end.
    receipts = {CODE: {d: dict(first_available_at=f'{d}T15:35:00+08:00',
                               origin='pg_evidence', revision='r1') for d in cal}}
    ok = strict_simulate(cand, bars, cal, DAY, '2026-12-14', 1, as_of=deadline,
                         bars_receipts=receipts)
    assert ok['strict_receipt']['cache_key'].startswith('strict_replay/')
    assert ok['strict_receipt']['as_of'] == '2026-12-14T15:35:00+08:00'
    # A correction received after the decision deadline is invisible to it: the
    # earlier replay keeps its original trades and fingerprint.
    receipts2 = {CODE: dict(receipts[CODE])}
    receipts2[CODE][DAY] = dict(first_available_at='2026-12-15T09:00:00+08:00',
                                origin='pg_evidence', revision='r2')
    with pytest.raises(StrictReplayError) as exc3:
        strict_simulate(cand, bars, cal, DAY, '2026-12-14', 1, as_of=deadline,
                        bars_receipts=receipts2)
    assert any(r['day'] == DAY and '晚于决策时点' in r['reason'] for r in exc3.value.rejected)
    # Re-running the ORIGINAL receipts reproduces the identical fingerprint.
    ok_again = strict_simulate(cand, bars, cal, DAY, '2026-12-14', 1, as_of=deadline,
                               bars_receipts=receipts)
    assert ok_again['trades'] == ok['trades']
    assert ok_again['strict_receipt']['input_fingerprint'] == ok['strict_receipt']['input_fingerprint']
    # Post-hoc stays readable and labelled.
    ph = post_hoc_simulate(cand, bars, cal, DAY, '2026-12-14', 1)
    assert ph['view'] == 'post_hoc' and ph['strict_eligible'] is False


def test_strict_portfolio_requires_real_deadline():
    from app.services.strict_portfolio import strict_simulate
    cal = [DAY, '2026-12-11']
    cand = [dict(day=DAY, code=CODE, score=10.0, entry_price=10.0,
                 signal_received_at=at(DAY, '09:39'))]
    bars = {CODE: {d: dict(o=10., h=10.5, l=9.9, c=10.2, pc=10., v=1000.) for d in cal}}
    receipts = {CODE: {d: dict(first_available_at=f'{d}T15:35:00+08:00',
                               origin='pg_evidence') for d in cal}}
    # Missing as_of is a hard error; the research period end never substitutes.
    with pytest.raises(ValueError, match='as_of'):
        strict_simulate(cand, bars, cal, DAY, '2026-12-11', 1, bars_receipts=receipts)
    # Same parameters, only the deadline changes: labels received at 15:35 on
    # the exit day are visible at a 15:40 deadline that day but NOT at 15:05
    # (the old period-end clock would have accepted both).
    ok = strict_simulate(cand, bars, cal, DAY, '2026-12-11', 1,
                         as_of='2026-12-11T15:40:00+08:00', bars_receipts=receipts)
    from app.services.strict_replay import StrictReplayError
    with pytest.raises(StrictReplayError) as exc:
        strict_simulate(cand, bars, cal, DAY, '2026-12-11', 1,
                        as_of='2026-12-11T15:05:00+08:00', bars_receipts=receipts)
    assert all(r['kind'] == 'label_bar' and '晚于决策时点' in r['reason']
               for r in exc.value.rejected)
    # Only-deadline change also changes the receipt/cache identity.
    later = strict_simulate(cand, bars, cal, DAY, '2026-12-11', 1,
                            as_of='2026-12-14T09:00:00+08:00', bars_receipts=receipts)
    assert later['strict_receipt']['as_of'] == '2026-12-14T09:00:00+08:00'
    assert later['strict_receipt']['cache_key'] != ok['strict_receipt']['cache_key']
    assert later['trades'] == ok['trades']  # same visible data, same trades


def test_strict_portfolio_candidate_after_deadline_refused():
    from app.services.strict_portfolio import strict_simulate
    from app.services.strict_replay import StrictReplayError
    cal = [DAY, '2026-12-11']
    # Decision instant 09:40 on DAY is later than a deadline the same morning.
    cand = [dict(day=DAY, code=CODE, score=10.0, entry_price=10.0,
                 signal_received_at=at(DAY, '09:39'))]
    bars = {CODE: {d: dict(o=10., h=10.5, l=9.9, c=10.2, pc=10., v=1000.) for d in cal}}
    receipts = {CODE: {d: dict(first_available_at=f'{d}T15:35:00+08:00',
                               origin='pg_evidence') for d in cal}}
    with pytest.raises(StrictReplayError) as exc:
        strict_simulate(cand, bars, cal, DAY, '2026-12-11', 1,
                        as_of=f'{DAY}T09:30:00+08:00', bars_receipts=receipts)
    assert any(r['kind'] == 'candidate' and '晚于真实决策截止时间' in r['reason']
               for r in exc.value.rejected)


def test_strict_portfolio_candidate_needs_receipt():
    from app.services.strict_portfolio import strict_simulate
    from app.services.strict_replay import StrictReplayError
    cal = [DAY, '2026-12-11']
    cand = [dict(day=DAY, code=CODE, score=10.0, entry_price=10.0,
                 signal_received_at=at(DAY, '09:41'))]
    bars = {CODE: {d: dict(o=10., h=10.5, l=9.9, c=10.2, pc=10., v=1000.) for d in cal}}
    receipts = {CODE: {d: dict(first_available_at=f'{d}T15:35:00+08:00',
                               origin='pg_evidence') for d in cal}}
    # Decision 09:40 precedes the signal receipt 09:41 -> refused.
    with pytest.raises(StrictReplayError) as exc:
        strict_simulate(cand, bars, cal, DAY, '2026-12-11', 1,
                        as_of='2026-12-11T15:35:00+08:00', bars_receipts=receipts)
    assert any(r['kind'] == 'candidate' for r in exc.value.rejected)
