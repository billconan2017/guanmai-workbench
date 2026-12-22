"""Versioned paper observation funnel; capacity is not a position target."""
import math
from collections import Counter

VERSION = 'close-auction-funnel-v2'
STRATEGY = 'close_auction_v2'
LIMITS = {'observation': 30, 'auction': 10, 'per_industry': 5}

def observation_pool(rows):
    selected, decisions, seen, groups = [], [], set(), Counter()
    for row in rows:
        code = str(row.get('code') or '')
        if not code or code in seen:
            continue
        seen.add(code)
        amount, price = row.get('amount'), row.get('price')
        valid = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        reason = None
        if not code.startswith(('00', '60')) or any(x in str(row.get('name', '')).upper() for x in ('ST', '退')):
            reason = '不在普通沪深主板范围'
        elif (row.get('overlap') or 0) < 2:
            reason = '热点交集不足两类'
        elif not valid(amount) or amount < 1e8 or not valid(price) or price <= 0:
            reason = '成交额不足1亿或参考价缺失'
        elif groups[row.get('industry') or '未归类'] >= LIMITS['per_industry']:
            reason = '同一行业观察容量已满'
        elif len(selected) >= LIMITS['observation']:
            reason = '观察容量已满，按证据交集/行业聚集/成交额排序'
        if reason is None:
            selected.append(row)
            groups[row.get('industry') or '未归类'] += 1
        decisions.append({'code': code, 'name': row.get('name', code), 'selected': reason is None,
                          'reason': reason or '满足盘后条件，等待次日竞价'})
    return {'version': VERSION, 'limits': LIMITS, 'rows': selected, 'decisions': decisions,
            'note': '观察容量30、同行业5、竞价容量10；不凑数，不等于仓位或买入数量。'}


def auction_diagnostics(observation, auction, day, chosen, eligible):
    """Describe evidence gaps separately from actual rule exclusions."""
    from app.liangmai.parsing import number, source_date
    from app.services.workbench import code_of, score_short
    indexed = {code_of(r): r for r in auction}
    result = []
    for row in observation:
        code = row['code']; item = indexed.get(code)
        status, reason = 'excluded', '竞价不满足原规则'
        if code in chosen:
            status, reason = 'selected', '竞价通过，等待开盘承接'
        elif item is None:
            status, reason = 'missing', '竞价排行未覆盖，无法判定强弱'
        elif source_date(item.get('time')) != day:
            status, reason = 'missing', '竞价日期不匹配，等待有效数据'
        elif code in eligible:
            reason = '竞价排序超出入选容量'
        else:
            pct = number(item.get('qczf'))
            factors = score_short({'auction_amount': number(item.get('qccje')),
                                   'auction_pct': pct, 'auction_order': number(item.get('qcwtje'))}, 'pre')
            if pct is None:
                status, reason = 'missing', '竞价涨幅字段缺失'
            elif pct < 1 or pct > 8:
                reason = '竞价涨幅不在1%–8%范围'
            elif any(f['points'] is None for f in factors):
                status, reason = 'missing', '竞价评分字段缺失'
            elif sum(f['points'] for f in factors) < 60:
                reason = '竞价评分低于60'
        result.append({'code': code, 'name': row.get('name', code), 'selected': code in chosen,
                       'status': status, 'reason': reason})
    return result
