"""Rule-derived reference prices, distinct from vendor limits and execution evidence.
2026 ordinary mainland A shares only; special statuses need independent confirmation.
Rules: https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml
"""
from decimal import Decimal, ROUND_HALF_UP
from app.liangmai.parsing import number, source_date, records, snapshot_records


def reference_limits(code, name, quote, day, pool_upper=None):
    missing=lambda why: {'status':'unavailable','reason':why,'upper':None,'lower':None}
    if not name or any(s in name.upper() for s in ('ST','退')) or name.upper().startswith(('N','C')):
        return missing('特殊状态或简称缺失，未套用普通股票规则')
    if not '2026-01-01'<=day<='2026-12-31':return missing('该历史日期未纳入本版规则核验')
    rate='0.20' if code.startswith(('300','301','688')) else '0.10' if code.startswith(('000','001','002','003','600','601','603','605')) else None
    if rate is None:return missing('该证券类别尚未纳入计算')
    base=number(quote.get('yc'))
    if source_date(quote.get('t'))!=day or base is None or base<1:
        return missing('缺少同日行情前收盘参考价，或低价边界尚未核验')
    base=Decimal(str(quote['yc']));r=Decimal(rate);tick=Decimal('0.01')
    upper=(base*(1+r)).quantize(tick,rounding=ROUND_HALF_UP)
    lower=(base*(1-r)).quantize(tick,rounding=ROUND_HALF_UP)
    observed_upper=number(pool_upper)
    conflict=observed_upper is not None and Decimal(str(observed_upper))!=upper
    for field in ('p','o','h','l'):
        value=number(quote.get(field))
        if value is not None and value>0 and not float(lower)<=value<=float(upper):conflict=True
    return {'status':'conflict' if conflict else 'calculated','upper':float(upper),'lower':float(lower),
            'base':float(base),'rate_pct':float(r*100),'date':day,'source_at':quote['t'],
            'source':'market_quote/market_snapshot_all.yc','rounding':'十进制四舍五入至0.01元',
            'upper_crosscheck':'冲突' if conflict else '与股池涨停价一致' if observed_upper is not None else '暂无股池值可对照',
            'execution_eligible':False,
            'reason':'普通涨跌幅规则下的计算参考；新股无涨跌幅限制期、重新上市等特殊情形需另行确认；不覆盖原始接口值或历史执行记录'}


def from_evidence(ev, code, day, pool_upper=None):
    def data(key):
        item=ev.get(key,{})
        return item.get('payload') if item.get('status') in ('ready','local') else []
    names={str(r.get('dm') or r.get('code') or '').split('.')[0]:r.get('mc') or r.get('name') for r in records(data('basic_stock_list'))}
    quotes=snapshot_records(data('market_quote:'+code))+snapshot_records(data('market_snapshot_all'))
    matches=[r for r in quotes if r['code']==code and source_date(r.get('t'))==day]
    quote=max(matches,key=lambda r:str(r.get('t')),default={})
    return reference_limits(code,names.get(code),quote,day,pool_upper)
