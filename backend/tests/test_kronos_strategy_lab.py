"""Fusion-lab selection logic: no GPU, no inference, frozen-cohort discipline."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('kronos_strategy_lab', ROOT / 'scripts/kronos_strategy_lab.py')
lab = importlib.util.module_from_spec(spec)
sys.modules['kronos_strategy_lab'] = lab
spec.loader.exec_module(lab)


def cand(day, code, predicted, nets, score=50, variant='complete'):
    return dict(variant=variant, day=day, code=code, name=code, score=score,
                entry_price=10.0, window_end='2025-06-30', predicted=predicted,
                paths={e: {'status': 'reference', 'net_pct': v, 'exit_day': day}
                       for e, v in zip(lab.EXITS, nets)})


def test_common_window_requires_all_five_exits_reference():
    good = cand('2025-03-03', '000001', .05, [1, 1, 1, 1, 1])
    partial = cand('2025-03-03', '000002', .05, [1, 1, 1, 1, 1])
    partial['paths']['close3'] = {'status': 'blocked_proxy'}
    nan = cand('2025-03-03', '000003', .05, [1, 1, float('nan'), 1, 1])
    assert lab.common_window([good, partial, nan]) == [good]


def test_percentile_ranks_average_ties():
    assert lab.pct_rank([1, 2, 3]) == [0.0, 0.5, 1.0]
    assert lab.pct_rank([7, 7]) == [0.5, 0.5]
    assert lab.pct_rank([5]) == [0.0]


def test_gate_and_topk_select_on_prediction_only():
    rows = [cand('2025-03-03', f'00000{i}', p, [p * 100] * 5)
            for i, p in enumerate((.01, .02, .03, .04))]
    picked, nets = lab.evaluate(rows, 'close5', gate=(0.5, 1.0))
    assert {p['code'] for p in picked} == {'000002', '000003'}
    picked, _ = lab.evaluate(rows, 'close5', topk=1)
    assert [p['code'] for p in picked] == ['000003']
    # blend=0 must rank purely by strategy score, ignoring the prediction.
    scored = [cand('2025-03-03', '000001', .04, [1] * 5, score=10),
              cand('2025-03-03', '000002', .01, [1] * 5, score=90)]
    picked, _ = lab.evaluate(scored, 'close5', blend=0.0, topk=1)
    assert [p['code'] for p in picked] == ['000002']


def test_segment_excludes_windows_reaching_past_the_boundary():
    inside = cand('2025-06-20', '000001', .05, [1] * 5)
    spill = cand('2025-06-27', '000002', .05, [1] * 5)
    spill['window_end'] = '2025-07-04'
    assert lab.segment([inside, spill], '2025-01-01', '2025-06-30') == [inside]


def test_metrics_match_frozen_evidence_formula():
    m = lab.metrics([2.0, -1.0, 0.0])
    assert m['count'] == 3 and m['wins'] == 1 and m['losses'] == 1 and m['flat'] == 1
    assert m['mean_net_pct'] == pytest.approx(0.333)
    assert m['profit_factor'] == pytest.approx(2.0)
    assert m['win_rate'] == pytest.approx(33.33)
    assert m['win_interval'] == lab.wilson(1, 3)
    assert lab.metrics([])['mean_net_pct'] is None