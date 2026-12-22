"""Frozen historical breadth gate; checks prior-session evidence only."""
VERSION='market-confirm-v3'

def check(market):
    if not market or market.get('sample',0)<3000:return {'state':'unknown','reason':'历史有效行情不足3000只'}
    up=market.get('advance_pct');drop=market.get('drop5_pct')
    if up is None or drop is None:return {'state':'unknown','reason':'市场广度字段缺失'}
    if up<45:return {'state':'rejected','reason':'上涨家数不足45%'}
    if drop>=5:return {'state':'rejected','reason':'跌幅至少5%的股票占比达到5%'}
    return {'state':'confirmed','reason':'市场广度及大跌股比例通过'}

def prior_market(day,calendar,days):
    if day not in calendar:return None
    i=calendar.index(day)
    return days.get(calendar[i-1]) if i else None
