"""Read-only, date-scoped observations for the daily paper report.

No database, broker or strategy imports. Only the accepted ledger can populate
selected. Opening observers never contribute capital or account fills.
"""
import json
from datetime import date
from pathlib import Path
import re


DUAL, PULL, LEADER = '正式池双验', '正式竞价回踩', '龙头首阴'
PILOTS = {'four': '旧四板对照', 'joint': '联合双验', 'dual': DUAL,
          'reclaim': PULL, 'choice': '统一择一'}
REJECTED = {'限价或单一价', '偏离确认价', '执行涨幅不合格', '资金或量能不足'}


def _text(value, default=''):
    """Never include tracebacks, paths, request parameters or source JSON."""
    if not isinstance(value, str) or not value or re.search(
            r'[/\\\r\n{}=]|[a-zA-Z0-9_-]{16,}|token|password|secret|apikey|密钥|密码', value, re.I):
        return default
    return value[:90]


def _rows(values):
    return [r for r in values if isinstance(r, dict)] if isinstance(values, list) else []


def _items(value):
    return value if isinstance(value, dict) else {}


def _read(path, day):
    if not isinstance(path, (str, Path)) or not Path(path).is_absolute():
        return {}
    try:
        path = Path(path)
        if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            return {}
        data = _items(json.loads(path.read_text(encoding='utf-8')))
    except (ValueError, OSError, RecursionError):
        return {}
    return data if data.get('day') == day else {}


def _candidate(code, row, state, reason, signal=False, fill=False):
    rank = row.get('rank')
    return dict(code=code, name=_text(row.get('name')), rank=rank if type(rank) is int else None,
                state=state, reason=_text(reason, '待核对'), signal=bool(signal or fill), fill=fill)


def _group(name, scope, status, rows, missing=None):
    rows = [r for r in rows if re.fullmatch(r'[0-9]{6}', str(r['code']))]
    rows.sort(key=lambda r: (r['rank'] or 999, r['code']))
    return dict(strategy=name, scope=scope, status=_text(status, '待核对'), candidates=rows,
                missing_auction=missing if type(missing) is int else None)


def _solo(key, doc, names):
    code = doc.get('code')
    if not isinstance(code, str):
        return []
    track = _items(_items(doc.get('comparisons')).get('联合双验'))
    phase = track.get('phase')
    order = next((o for o in _rows(doc.get('orders')) if o.get('simulation') is True
                  and o.get('code', code) == code), None)
    gap = (doc.get('inactive') or doc.get('missing') or doc.get('blocked')
           or doc.get('mark_missing') or doc.get('revisions_after_fill') or phase == '缺证')
    reason = track.get('reason') or doc.get('primary')
    if order:
        state = '独立试单'
        reason = _text(order.get('reason'), '双确认后次分钟验价通过')
        if gap:
            reason += '，后续证据待核'
    elif gap:
        state = '缺证'
        reason = gap[0] if isinstance(gap, list) else reason
    elif phase == '等待' or (key == 'four' and not doc.get('finished') and
             ('等待' in _text(reason) or not doc.get('results'))):
        state = '观察中'
    elif phase in ('放弃', '未入选') or doc.get('finished') or key == 'four':
        state = '未通过'
    else:
        state = '观察中'
    return [_candidate(code, dict(name=names.get(code)), state, reason, fill=bool(order))]


def _pool(key, doc):
    events = {str(r.get('code')): r for r in _rows(doc.get('events'))}
    orders = {str(r.get('code')) for r in _rows(doc.get('orders')) if r.get('simulation') is True}
    signals = {str(r.get('code')) for r in _rows(doc.get('signals'))}
    logs = {}
    for log in _rows(doc.get('log')):
        parts = str(log.get('id')).split('|')
        if len(parts) == 3 and parts[-1] in (DUAL, PULL, '正式池回踩'):
            strategy = DUAL if parts[-1] == DUAL else PULL
            logs.setdefault(parts[1], []).append(strategy+' · '+_text(log.get('why')))
    result = []
    for code, raw in _items(doc.get('roster')).items():
        stock = _items(raw)
        event = events.get(code, {})
        reason, state = event.get('reason'), '观察中'
        fill = code in orders
        signal = code in signals
        if key == 'choice':
            signal = code in logs
            reason = '；'.join(logs.get(code, [])) or doc.get('status')
            if fill:
                state = '试验择一'
            elif signal:
                state = '未成交'
            elif doc.get('finished'):
                state = '待核对' if '缺' in _text(reason) else '未收到信号'
                reason = '未收到该股可执行信号，见同池双验与回踩' if state == '未收到信号' else reason
        elif key == 'dual':
            phase = _items(_items(doc.get('tracks')).get(code)).get('phase')
            reason = reason or _items(event.get('result')).get('reason') or phase
            if signal:
                state = '已发信号'
            elif phase in ('放弃', '未入选'):
                state = '未通过'
            elif phase == '缺证' or doc.get('finished'):
                state = '缺证'
        else:
            stop = _items(doc.get('stopped')).get(code)
            if fill:
                state, reason = '独立试单', '回踩转强后次分钟验价通过'
            elif stop:
                state, reason = ('未通过' if _text(stop) in REJECTED else '缺证'), stop
            elif code in _items(doc.get('pending')):
                state, reason = '待验价', '等待次分钟验价'
            elif orders:
                state, reason = '未成交', '回踩试验已选其他候选'
            elif doc.get('finished'):
                state = '未触发' if event else '缺证'
        result.append(_candidate(code, stock, state, reason or doc.get('status'), signal, fill))
    return result


def _pilot(day, config):
    docs = {key: _read(config.get(key), day) for key in PILOTS}
    names = {d['code']: d['name'] for d in docs.values()
             if isinstance(d.get('code'), str) and d.get('name')}
    groups = []
    for key, doc in docs.items():
        solo = key in ('four', 'joint')
        status = doc.get('primary') if solo else doc.get('status')
        if not doc:
            status = '未收到当日记录'
        elif not doc.get('finished'):
            status = '采集中 · ' + _text(status, '待判')
        rows = _solo(key, doc, names) if solo else _pool(key, doc)
        groups.append(_group(PILOTS[key], '首日择一试验' if key == 'choice' else '独立观察',
                             status, rows, doc.get('missing_auction')))
    return groups


def _daily(report, selected):
    groups = []
    roster = {r['code']: r for r in _rows(report.get('roster')) if isinstance(r.get('code'), str)}
    for name in (DUAL, PULL, LEADER):
        def index(field):
            return {r['code']: r for r in _rows(report.get(field))
                    if r.get('strategy') == name and isinstance(r.get('code'), str)}
        checks, decisions = index('assessments'), index('decisions')
        bought = {r['code'] for r in selected if r['strategy'] == name}
        codes = set(checks) | set(decisions) | bought
        if name != LEADER:
            codes.update(k for k, row in roster.items() if row.get('formal') is True)
        else:
            codes.update(k for k, row in roster.items() if row.get('board'))
        rows = []
        for code in codes:
            check, decision = checks.get(code, {}), decisions.get(code, {})
            state = _text(check.get('state'), '待核对')
            reason = check.get('reason') or '无该股逐项记录'
            if decision:
                state = {'invalid': '缺证', 'blocked': '受阻', 'observed': '暂停期观察',
                         'paused': '暂停'}.get(_text(decision.get('state')), '待核对')
                reason = decision.get('reason')
            if code in bought:
                state = '已买入'
                reason = ' · '.join(filter(None, [_text(check.get('reason')), _text(reason)]))
            signal = (decision and decision.get('state') != 'invalid') or check.get('state') in ('信号','仅观察')
            rows.append(_candidate(code, roster.get(code, decision), _text(state), reason, signal, code in bought))
        stat = next((s for s in _rows(report.get('strategies')) if s.get('strategy') == name), {})
        status = report.get('source_status') or report.get('status')
        if type(stat.get('gaps')) is int and stat['gaps']:
            status = f"{_text(status)} · {stat['gaps']} 项缺证"
        groups.append(_group(name, '常驻模拟', status, rows))
    return groups


def digest(day: str, config: dict, shadow: dict) -> dict:
    """Summarize opening receipts and accepted buys without replay or writes."""
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('交易日必须为 YYYY-MM-DD')
    config, shadow = _items(config), _items(shadow)
    gate = _items(shadow.get('gate'))
    report = _items(shadow.get('report'))
    passed = (gate.get('status') == 'passed' and report.get('day') == day
              and shadow.get('simulation', True) is True)
    selected = []
    if passed:
        eligible = (DUAL, PULL) if config.get('day') == day else (DUAL, PULL, LEADER)
        for order in _rows(report.get('orders')):
            at = str(order.get('at', ''))
            if (order.get('side') == 'buy' and order.get('simulation') is True
                    and order.get('strategy') in eligible
                    and re.fullmatch(r'[0-9]{6}', _text(order.get('code')))
                    and at[:10] == day and re.fullmatch(r'\d\d:\d\d:\d\d', at[11:19])):
                rank = order.get('rank')
                detail = _text(order.get('reason'), '当日模拟买入')
                if type(rank) is int:
                    detail += f'，竞价第 {rank} 名'
                selected.append(dict(code=order['code'], name=_text(order.get('name')),
                                     strategy=_text(order.get('strategy')), at=at[11:19],
                                     reason=detail))
    screening = _items(shadow.get('screening'))
    observing = (not passed and gate.get('status') != 'passed' and screening.get('observation_only') is True
                 and screening.get('day') == day and config.get('day') != day)
    if config.get('day') == day:
        groups = _pilot(day, config)
        preview = _items(shadow.get('preview'))
        if preview.get('day') == day:
            leader = _daily(preview, [])[-1]
            leader['scope'] = '龙头观察，不计成交'
            groups.append(leader)
    elif observing:
        groups = _daily(screening, [])
        for group in groups:
            group['scope'] = '每日观察，不计成交'
    else:
        groups = _daily(report, selected) if passed else []
    reason = (_text(report.get('summary') or report.get('status'), '当日模拟已核对') if passed else
              '等待当日账本' if gate.get('status') == 'passed' else _text(gate.get('reason'), '等待实测验收'))
    lines = []
    for g in groups:
        label = f"{g['strategy']} · {g['scope']} · {g['status']}"
        if g['missing_auction']:
            label += f" · 竞价缺数 {g['missing_auction']} 只"
        detail = '；'.join(f"{r['name']}{r['code']} {r['state']}（{r['reason']}）" for r in g['candidates'])
        lines.append(label + ('　'+detail if detail else ''))
    if selected:
        lines.extend(f"常驻模拟 · {r['at']} {r['strategy']} {r['name']}{r['code']} · {r['reason']}"
                     for r in selected)
    else:
        label = '常驻未买入' if passed else '常驻待核对' if gate.get('status') == 'passed' else '常驻未核准'
        lines.append(label + ' · ' + reason)
    if observing:
        item = _items(screening.get('preferred'))
        code = _text(item.get('code'))
        if re.fullmatch(r'[0-9]{6}', code) and item.get('strategy') in (DUAL,PULL,LEADER):
            lines.append(f"仅观察 · {_text(item['strategy'])} {_text(item.get('name'))}{code}，不计成交")
        else:
            lines.append('仅观察 · '+_text(screening.get('summary'), '尚未选出'))
    return dict(day=day, gate=_text(gate.get('status'), 'unknown'), reason=reason,
                strategies=groups, selected=selected, lines=lines)
