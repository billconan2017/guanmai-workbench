"""策略实验室：Kronos 预测 × 现行研究策略的离线融合推导与回测。

冻结纪律（继承 K0）：
- 独立 kronos_venv、离线权重、固定种子；不写任何交易代码/账户。
- 这是研究实验，不走 K0 的 p1/S5 生产门槛，也不解除研究冻结；
  所有结论仅作为候选假设，须经生产 gate 与纸面观察后才可能升级。
- 预测只用信号日及之前的数据；Kronos 输入=信号日收盘前 400 根前复权六字段。
- 退出评估沿用 study_five_day_exits.evaluate（次日开盘参考价入场，T+1 起算）。
- 参数只在训练段（2025H1）选择；留后段只读验证，不回头换参数。
"""
import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from math import isfinite
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
sys.path.insert(0, str(ROOT / 'tools'))

# kronos_venv 没有 sqlalchemy 等应用依赖；只加载纯函数模块，不碰 app.services.research 链。
import importlib.util


def _load_pure(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_evolved = _load_pure('lab_evolved_research', ROOT / 'backend/app/services/evolved_research.py')
STRATEGY_VERSION = _evolved.VERSION
select = _evolved.select


def wilson(wins, n):
    if not n:
        return None
    z = 1.96
    p = wins / n
    den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * (p * (1 - p) / n + z * z / (4 * n * n)) ** .5 / den
    return [round((center - half) * 100, 1), round((center + half) * 100, 1)]


def metrics(values):
    # 与 backend/app/services/strategy_evidence.metrics 同源同公式（纯函数内联，避免应用依赖）。
    n = len(values)
    wins = [v for v in values if v > 0]
    losses = [v for v in values if v < 0]
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = -sum(losses) / len(losses) if losses else None
    payoff = avg_win / avg_loss if avg_win is not None and avg_loss else None
    return {'count': n, 'wins': len(wins), 'losses': len(losses), 'flat': n - len(wins) - len(losses),
            'win_rate': round(len(wins) / n * 100, 2) if n else None, 'win_interval': wilson(len(wins), n),
            'mean_net_pct': round(sum(values) / n, 3) if n else None,
            'payoff_ratio': round(payoff, 3) if payoff is not None else None,
            'profit_factor': round(sum(wins) / -sum(losses), 3) if losses else None,
            'break_even_win_rate': round(100 / (1 + payoff), 2) if payoff is not None else None,
            'worst_trade_pct': min(values) if n else None, 'portfolio_drawdown': None}


import kronos_k0 as k0


def calendar_read(path):
    # 与 scripts/expand_strategy_sample.calendar_read 同逻辑（内联避免应用依赖链）。
    raw = json.loads(Path(path).read_text())
    raw = [x for group in raw for x in group] if raw and isinstance(raw[0], list) else raw
    return sorted({d[:4] + '-' + d[4:6] + '-' + d[6:8] if '-' not in d else d[:10] for d in raw})

LAB_VERSION = 'kronos-fusion-lab-v1'
SAMPLE = ROOT / 'data/research/expanded_strategy_sample.json'
FEATURE_CACHE = ROOT / 'data/research/evolved_feature_cache.json'
OUT_DIR = ROOT / 'data/research/kronos_lab'
TRAIN = ('2025-01-01', '2025-06-30')
HOLDOUTS = [('2025-07-01', '2025-12-31', '留后：2025下半年'),
            ('2026-01-01', '2026-06-30', '留后：2026上半年')]
EXITS = ['close1', 'close3', 'close5', 'tp5_sl5', 'tp8_sl5']
HORIZON = 5


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_candidates():
    raw = json.loads(SAMPLE.read_text())
    cache = json.loads(FEATURE_CACHE.read_text())
    assert cache['source_sha256'] == sha(SAMPLE), '特征缓存与样本指纹不一致，先重跑 evolve 链路'
    cal = calendar_read(ROOT / 'data/research/trade_calendar_for_research.json')
    selected = {v: select(cache['rows'], v, cal) for v in ('entry_only', 'context', 'complete')}
    # 退出路径来自 evolve_research_strategy 的冻结产物；缺失 future 不替换入选。
    evolved = json.loads((ROOT / 'data/research/evolved_research.json').read_text())
    paths = {}
    for variant, rows in evolved['selected'].items():
        for r in rows:
            paths[(variant, r['day'], r['code'])] = r
    out = []
    for variant, rows in selected.items():
        for r in rows:
            e = paths.get((variant, r['day'], r['code']))
            if not e:
                continue
            out.append(dict(variant=variant, day=r['day'], code=r['code'], name=r['name'],
                            score=r['score'], entry_price=e['entry_price'],
                            window_end=e.get('window_end'), paths=e['paths']))
    return out, evolved, cal


def predict_all(cands, cal, out):
    """按信号日分组批量推理；预测值落盘缓存，重跑不重复烧 GPU。"""
    cache_path = out / 'predictions.json'
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    todo = defaultdict(list)
    for c in cands:
        key = c['day'] + '/' + c['code']
        if key not in cache:
            todo[c['day']].append(c)
    if todo:
        torch, predictor = k0.load_runtime()
        prices = k0.Prices()
        failures = []
        try:
            for day in sorted(todo):
                group = []
                for c in todo[day]:
                    symbol = c['code'] + ('.SH' if c['code'].startswith(('6', '9')) else
                                          '.BJ' if c['code'].startswith(('4', '8', '92')) else '.SZ')
                    try:
                        stamps, values = prices.features(symbol, day)
                        group.append((symbol, stamps, values, c))
                    except (ValueError, OSError) as e:
                        failures.append(dict(day=day, code=c['code'], stage='features', reason=str(e)))
                for start in range(0, len(group), 16):
                    batch = group[start:start + 16]
                    try:
                        future, paths_, seconds = k0.predict(
                            torch, predictor, [(s, st, v) for s, st, v, _ in batch],
                            cal, day, HORIZON, 'lab')
                    except (RuntimeError, ValueError) as e:
                        failures.extend(dict(day=day, code=c['code'], stage='predict', reason=str(e))
                                        for _, _, _, c in batch)
                        continue
                    for (symbol, _, values, c), path in zip(batch, paths_):
                        close = values[-1][3]
                        cache[day + '/' + c['code']] = dict(
                            predicted=path[-1] / close - 1,
                            path=[p / close - 1 for p in path],
                            signal_close=close, seconds=seconds)
                print(f"{day} 推理完成 {len(group)} 只", flush=True)
        finally:
            prices.close()
        cache_path.write_text(json.dumps(dict(cache=cache, failures=failures), ensure_ascii=False))
        return {k: v for k, v in cache.items()}, failures
    return cache['cache'], cache.get('failures', [])


def attach(cands, preds):
    rows = []
    for c in cands:
        p = preds.get(c['day'] + '/' + c['code'])
        if not p or not isfinite(p['predicted']):
            continue
        rows.append({**c, 'predicted': p['predicted'], 'pred_path': p['path']})
    return rows


def common_window(rows):
    """只保留五种退出全部 reference 的共同成熟样本，避免不同 exit 的样本集偏差。"""
    return [r for r in rows if all(r['paths'].get(e, {}).get('status') == 'reference'
                                   and isfinite(r['paths'][e].get('net_pct', float('nan')))
                                   for e in EXITS)]


def pct_rank(values):
    """同日内按预测值百分位（0~1），并列取平均秩。"""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2 / max(1, len(order) - 1)
        for t in range(i, j + 1):
            ranks[order[t]] = avg
        i = j + 1
    return ranks


def evaluate(rows, exit_id, gate=None, blend=None, topk=None):
    """gate: (lo,hi) 预测百分位区间；blend: w*pct(pred)+(1-w)*pct(score)；topk: 每日前k。"""
    by_day = defaultdict(list)
    for r in rows:
        by_day[r['day']].append(r)
    picked, nets = [], []
    for day, rs in sorted(by_day.items()):
        pr = pct_rank([r['predicted'] for r in rs])
        sr = pct_rank([r['score'] for r in rs])
        for r, p, s in zip(rs, pr, sr):
            r['_rank'] = p if blend is None else blend * p + (1 - blend) * s
        rs = sorted(rs, key=lambda r: -r['_rank'])
        if gate:
            rs = [r for r in rs if gate[0] <= r['_rank'] <= gate[1]]
        if topk:
            rs = rs[:topk]
        for r in rs:
            path = r['paths'].get(exit_id)
            if path and path['status'] == 'reference' and isfinite(path.get('net_pct', float('nan'))):
                picked.append(dict(day=day, code=r['code'], variant=r['variant'],
                                   predicted=r['predicted'], rank=r['_rank'],
                                   net_pct=path['net_pct'], exit_day=path['exit_day']))
                nets.append(path['net_pct'])
    return picked, nets


def segment(rows, start, end):
    return [r for r in rows if start <= r['day'] <= end and (r.get('window_end') or '9999') <= end]


def summarize(rows, exit_id, **kw):
    picked, nets = evaluate(rows, exit_id, **kw)
    return {**metrics(nets), 'days': len({p['day'] for p in picked})}, picked


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--predict', action='store_true', help='跑 Kronos 推理（需 GPU，盘后/周末）')
    ap.add_argument('--analyze-only', action='store_true')
    args = ap.parse_args()
    now = datetime.now().astimezone()
    if now.strftime('%H:%M') >= '09:00' and now.strftime('%H:%M') < '15:01' and now.weekday() < 5:
        raise SystemExit('交易时段禁止推理（继承 K0 纪律）')
    out = OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    cands, evolved, cal = load_candidates()
    print(f"候选 {len(cands)} 条（entry_only/context/complete），信号日 {len({c['day'] for c in cands})} 个")
    if args.predict:
        preds, failures = predict_all(cands, cal, out)
    else:
        cp = out / 'predictions.json'
        if not cp.exists():
            raise SystemExit('缺少 predictions.json，先 --predict')
        blob = json.loads(cp.read_text())
        preds, failures = blob['cache'], blob.get('failures', [])
    rows = common_window(attach(cands, preds))
    print(f"共同成熟可评估 {len(rows)} 条；推理失败 {len(failures)} 条")

    report = dict(version=LAB_VERSION, generated_at=now.isoformat(),
                  strategy_version=STRATEGY_VERSION, kronos_seed=k0.SEED,
                  source_sha256=sha(SAMPLE), feature_cache_sha256=sha(FEATURE_CACHE),
                  evolved_sha256=sha(ROOT / 'data/research/evolved_research.json'),
                  script_sha256=sha(Path(__file__)),
                  research_only=True,
                  note='研究实验：未走生产 p1/S5 门槛，不解除冻结，不写交易代码；候选须经 gate+纸面观察。',
                  candidates=len(cands), evaluated=len(rows), prediction_failures=failures)

    # 1) Kronos 在这批策略候选上的判别力（IC / 分组）
    ic_rows = []
    for variant in ('entry_only', 'context', 'complete'):
        vr = [r for r in rows if r['variant'] == variant]
        for exit_id in EXITS:
            paired = [(r['predicted'], r['paths'][exit_id]['net_pct']) for r in vr
                      if r['paths'].get(exit_id, {}).get('status') == 'reference']
            if len(paired) < 20:
                continue
            xs, ys = zip(*paired)
            n = len(xs)
            mx, my = sum(xs) / n, sum(ys) / n
            cov = sum((x - mx) * (y - my) for x, y in paired)
            vx = sum((x - mx) ** 2 for x in xs) ** .5
            vy = sum((y - my) ** 2 for y in ys) ** .5
            ic = cov / (vx * vy) if vx and vy else None
            # 按预测值分三组看平均净收益
            tercile = sorted(paired, key=lambda t: t[0])
            k = n // 3
            groups = [tercile[:k], tercile[k:2 * k], tercile[2 * k:]]
            ic_rows.append(dict(variant=variant, exit=exit_id, n=n, pearson_ic=round(ic, 4) if ic else None,
                                bottom=round(sum(y for _, y in groups[0]) / len(groups[0]), 3),
                                middle=round(sum(y for _, y in groups[1]) / len(groups[1]), 3),
                                top=round(sum(y for _, y in groups[2]) / len(groups[2]), 3)))
    report['kronos_discrimination'] = ic_rows

    # 2) 训练段选参：variant × exit × gate × blend × topk
    train = segment(rows, *TRAIN)
    grid = []
    for variant in ('entry_only', 'context', 'complete'):
        vr = [r for r in train if r['variant'] == variant]
        if len(vr) < 30:
            continue
        for exit_id in EXITS:
            for gate in (None, (0.5, 1.0), (0.6, 1.0), (0.8, 1.0)):
                for blend in (None, 0.5):
                    for topk in (None, 3):
                        s, _ = summarize(vr, exit_id, gate=gate, blend=blend, topk=topk)
                        s.update(variant=variant, exit=exit_id,
                                 gate=list(gate) if gate else None, blend=blend, topk=topk)
                        grid.append(s)
    qualified = [g for g in grid if g['count'] >= 30 and (g['mean_net_pct'] or -99) > 0
                 and (g['profit_factor'] or 0) >= 1.2 and (g['win_rate'] or 0) >= 50]
    qualified.sort(key=lambda g: (-(g['mean_net_pct'] or 0), -(g['profit_factor'] or 0)))
    winners = qualified[:5]
    report['training_grid_size'] = len(grid)
    report['training_qualified'] = len(qualified)
    report['selected_candidates'] = winners
    # 每日组合曲线（等权、按信号日），供回撤与稳定性检查
    curves = {}
    for w in winners:
        picked, _ = evaluate([r for r in rows if r['variant'] == w['variant']], w['exit'],
                             gate=tuple(w['gate']) if w['gate'] else None, blend=w['blend'], topk=w['topk'])
        by_day = defaultdict(list)
        for p in picked:
            by_day[p['day']].append(p['net_pct'])
        curves[w['variant'] + '/' + w['exit'] + '/' + str(w['gate']) + '/' + str(w['blend']) + '/' + str(w['topk'])] = [
            dict(day=d, n=len(v), mean_net_pct=round(sum(v) / len(v), 3)) for d, v in sorted(by_day.items())]
    report['daily_curves'] = curves

    # 3) 留后段只读验证（不回头换参数）
    holdout_results = []
    for w in winners:
        entry = dict(candidate={k: w[k] for k in ('variant', 'exit', 'gate', 'blend', 'topk')},
                     training={k: w[k] for k in ('count', 'mean_net_pct', 'win_rate', 'profit_factor')},
                     holdouts=[])
        for start, end, label in HOLDOUTS:
            seg = segment([r for r in rows if r['variant'] == w['variant']], start, end)
            s, picked = summarize(seg, w['exit'], gate=tuple(w['gate']) if w['gate'] else None,
                                  blend=w['blend'], topk=w['topk'])
            entry['holdouts'].append(dict(label=label, **{k: s[k] for k in
                                     ('count', 'days', 'mean_net_pct', 'win_rate', 'profit_factor', 'worst_trade_pct')}))
        tests = entry['holdouts']
        entry['pass_holdout'] = all((t['count'] or 0) >= 15 and (t['mean_net_pct'] or -99) > 0
                                    and (t['profit_factor'] or 0) >= 1.2 for t in tests)
        holdout_results.append(entry)
    report['holdout_validation'] = holdout_results

    # 4) 基线对照：现行策略不加 Kronos（同 variant 同 exit 全量）
    baseline = []
    for variant in ('entry_only', 'context', 'complete'):
        for exit_id in EXITS:
            seg = segment([r for r in rows if r['variant'] == variant], TRAIN[0], HOLDOUTS[-1][1])
            s, _ = summarize(seg, exit_id)
            baseline.append(dict(variant=variant, exit=exit_id,
                                 **{k: s[k] for k in ('count', 'mean_net_pct', 'win_rate', 'profit_factor')}))
    report['baseline_no_kronos'] = baseline

    passed = [h for h in holdout_results if h['pass_holdout']]
    report['conclusion'] = (f"{len(passed)}/{len(winners)} 个候选通过双留后段验证" if winners
                            else '训练段无合格候选：Kronos 融合未产生可升级证据')
    report['decision'] = '仅研究候选；不修改线上策略与买卖权限'
    (out / 'fusion_report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k: report[k] for k in ('candidates', 'evaluated', 'training_qualified', 'conclusion')},
                     ensure_ascii=False))
    for h in holdout_results:
        print(json.dumps(h, ensure_ascii=False)[:400])


if __name__ == '__main__':
    main()