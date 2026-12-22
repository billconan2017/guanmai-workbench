"""Combine field-level evidence without turning partial data into execution approval."""
from app.liangmai.parsing import records, source_date, number


def payload(ev, key):
    item = ev.get(key, {})
    return item.get('payload') if item.get('status') in ('ready', 'local') else []


def membership(ev, code):
    key = 'sector_of_stock:' + code
    rows = records(payload(ev, key))
    def label(row):
        return str(row.get('name') or '').split('-')[-1]
    industry = next((label(r) for r in rows if str(r.get('code') or r.get('Code') or '').startswith('sw2_')), None)
    industry = industry or next((label(r) for r in rows if str(r.get('code') or r.get('Code') or '').startswith('sw_')), None)
    concepts = list(dict.fromkeys(label(r) for r in rows if str(r.get('code') or r.get('Code') or '').startswith('chgn_')))
    result = {'industry': industry, 'concepts': concepts, 'api': 'sector_of_stock',
              'collected_at': ev.get(key, {}).get('fetched_at'),
              'note': '采集时的行业/概念分类；上游未提供生效日期，不用于历史时点选股'}
    # Same-day vendor evidence wins; the local THS reference only fills gaps.
    from app.services import ths_taxonomy
    ref = ths_taxonomy.classify(code)
    if ref:
        if not result['industry']:
            result['industry'] = ref['industry']
            result['industry_source'] = ref.get('industry_source') or 'ths_local'
            result['industry_code'] = ref.get('industry_code')
            result['industry_asof'] = ref.get('industry_asof')
            result['api'] = 'ths_taxonomy'
            result['note'] = ths_taxonomy.source_note() or result['note']
        result['ths_industry'] = ref['industry']
        result['ths_industry_code'] = ref.get('industry_code')
        merged = list(dict.fromkeys(result['concepts'] + ref.get('concepts', [])))
        result['concepts'] = merged[:8]
    return result


def limit_evidence(ev, code, day):
    exact = []
    old_dates = set()
    for prefix in ('limit_prices:', 'paper_live_limits:'):
        for r in records(payload(ev, prefix + code)):
            d = source_date(r.get('t'))
            h, l = number(r.get('h')), number(r.get('l'))
            if d: old_dates.add(d)
            if d == day and h is not None and l is not None and h > l > 0:
                exact.append((h, l, r.get('source') or 'kline_stop_price_history'))
    pairs = {(h,l) for h,l,_ in exact}
    if len(pairs) == 1:
        h, l, source = exact[0]
        return {'status': 'ready', 'upper': h, 'lower': l, 'source': source, 'date': day,
                'note': '两侧价格匹配研究日期；不单独代表可以成交'}
    if len(pairs) > 1:
        return {'status': 'conflict', 'upper': None, 'lower': None, 'note': '同日涨跌停价冲突，暂停使用'}
    candidates = []
    for api in ('stockpool_strong', 'stockpool_broken_board', 'stockpool_subnew'):
        for r in records(payload(ev, api)):
            c = str(r.get('dm') or r.get('code') or '').split('.')[0]
            h = number(r.get('Ztp') if r.get('Ztp') is not None else r.get('ztp'))
            if c == code and h is not None and h > 0:
                candidates.append({'value': h, 'api': api, 'requested_date': day,
                                   'collected_at': ev.get(api, {}).get('fetched_at')})
    values = {x['value'] for x in candidates}
    return {'status': 'partial' if len(values) == 1 else 'conflict' if len(values) > 1 else 'missing',
            'upper': next(iter(values)) if len(values) == 1 else None, 'lower': None,
            'candidates': candidates, 'latest_limit_date': max(old_dates, default=None),
            'note': '池内涨停价仅供交叉核对；源日期未独立确认且缺跌停价，不作为模拟成交依据'}


def daily_coverage(bars, calendar, day, listing_date=None):
    base = sorted({d for r in calendar if (d := source_date(r)) and d < day})[-250:]
    listing=source_date(listing_date)
    sessions=[d for d in base if not listing or d>=listing]
    available={source_date(r.get('t')) for r in bars}
    missing=[d for d in sessions if d not in available]
    complete_calendar=len(base)==250 or bool(listing and base and base[0]<=listing<day)
    return {'expected':len(sessions),'present':len(set(sessions)&available),'missing':missing,
            'target':len(sessions) if listing and complete_calendar else 250,
            'listing_date':listing,'pre_listing_excluded':len(base)-len(sessions),
            'status':'ready' if complete_calendar and not missing else 'partial',
            'note':'核对最近250个交易日；仅按已核验上市日期排除上市前日期。停牌或源缺失不填零'}
