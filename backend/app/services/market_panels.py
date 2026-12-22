"""Dated research panels. All monetary values exposed here are in yuan."""
from collections import defaultdict
import re

from app.services.data_evidence import quote_time
from app.liangmai.parsing import dragon_records, emotion_for_date, number, records, source_date


PANEL_SOURCES = {
    'lhb-daily': ('lhb_daily', 'lhb_branch_stat', 'lhb_trader_records',
                  'lhb_stock_stat', 'lhb_institution_track', 'lhb_institution_detail'),
    # northbound_flow_overview 已摘除：交易所自 2024-08-19 起停止披露北向资金实时
    # 净买入，接口 northbound 行 netbuy/netin 均为 0，且不带日期字段（无法做交易日校验）。
    'capital-flow': ('flow_sector_map', 'flow_csrc_industry', 'flow_main_inflow_rank',
                     'flow_main_consecutive', 'flow_stock_stage_overview', 'flow_net_inflow_rank'),
    'auction-review': ('auction_morning_sector_pro', 'auction_morning_grab_amount',
                       'auction_morning_grab_turnover', 'auction_morning_grab_open',
                       'auction_morning_grab_change', 'auction_one_word_limit',
                       'auction_tail_grab_amount', 'auction_tail_grab_turnover',
                       'auction_tail_grab_close', 'auction_tail_grab_change'),
    'mood-snapshot': ('anomaly_emotion_cycle', 'stockpool_limit_up', 'stockpool_limit_down',
                      'stockpool_broken_board', 'stockpool_strong'),
    # Weekly/monthly strength boards are rolling windows: their row date is the
    # window start, not the session. They stay out of date-scoped panels.
    'intraday-monitor': ('monitor_new_high', 'monitor_new_low', 'monitor_turnover_surge',
                         'monitor_volume_surge_days', 'monitor_rise_days', 'monitor_fall_days'),
}

# Morning grabs rank the pre-open period 0 book; tail grabs rank the 14:57-15:00
# close cross (period 1) and are only published after 15:10.
AUCTION_OPENING = ('auction_morning_sector_pro', 'auction_morning_grab_amount',
                   'auction_morning_grab_turnover', 'auction_morning_grab_open',
                   'auction_morning_grab_change', 'auction_one_word_limit')
AUCTION_TAIL = ('auction_tail_grab_amount', 'auction_tail_grab_turnover',
                'auction_tail_grab_close', 'auction_tail_grab_change')
AUCTION_TAIL_RELEASE = '15:10'
# Official publication clocks (liangmai.pro docs 更新节奏, verified 2026-12-15).
# Before these times the panel really has no data for today; showing
# "采集失败/尚无截面" during the session was misleading.
RELEASE_TIMES = {
    'lhb-daily': '15:30',        # lhb_daily 交易日约 15:30 后更新
    'capital-flow': '15:40',     # flow_* 每日 15:40
    'intraday-monitor': '20:10',  # monitor_* 每日 20:10
}
# 注意：mood-snapshot 的 stockpool_* 盘中就能拿到，只有 anomaly_emotion_cycle 是 17:00
# 才发布；不能把整个面板押到 17:00，否则会丢掉盘中的涨停/炸板/强势池。
# Panels whose every source is published only after RELEASE_TIMES (so an
# intraday capture can never succeed and must not pretend to be collecting).
RELEASE_ONLY = {'capital-flow', 'intraday-monitor'}
GRAB_MORNING_TYPE = {'auction_morning_grab_amount':'1', 'auction_morning_grab_turnover':'2',
                     'auction_morning_grab_open':'3', 'auction_morning_grab_change':'4'}
GRAB_TAIL_TYPE = {'auction_tail_grab_amount':'1', 'auction_tail_grab_turnover':'2',
                  'auction_tail_grab_close':'3', 'auction_tail_grab_change':'4'}


CAPITAL_AMOUNT = 'flow_main_inflow_rank'
CAPITAL_RATE = 'flow_main_inflow_rate_rank'


def panel_sources(name, intraday=False):
    apis = PANEL_SOURCES[name]
    if intraday and name == 'capital-flow':
        return tuple(CAPITAL_RATE if api == CAPITAL_AMOUNT else api for api in apis)
    return apis


# These endpoints have no trade-date parameter. Their values belong only to the
# market date in the returned payload, regardless of when a request is made.
ARCHIVE_ONLY = {
    'flow_sector_map': '板块资金', 'flow_csrc_industry': '板块资金',
    'flow_main_inflow_rank': '个股资金', CAPITAL_RATE: '盘中个股主力资金',
    'anomaly_emotion_cycle': '情绪周期', 'lhb_branch_stat': '近五日营业部统计',
    'lhb_stock_stat': '近五日日榜个股统计', 'lhb_institution_track': '近五日机构追踪',
    'lhb_institution_detail': '机构席位明细',
    'flow_main_consecutive': '主力连续净流入', 'flow_stock_stage_overview': '阶段净流入率',
    'flow_net_inflow_rank': '全口径净流入榜',
    'monitor_new_high': '盘中创新高', 'monitor_new_low': '盘中新低',
    'monitor_turnover_surge': '盘中放量', 'monitor_volume_surge_days': '连续放量',
    'monitor_rise_days': '连涨天数', 'monitor_fall_days': '连跌天数',
}

# Monitor and stage-flow endpoints carry no trade-date parameter and stamp every
# row with the live session. Historical days must never be reconstructed from them.
LATEST_ONLY = {api for api in ARCHIVE_ONLY
               if api.startswith('monitor_') or api in
               ('flow_main_consecutive', 'flow_stock_stage_overview', 'flow_net_inflow_rank')}


def source_params(api, day, today):
    # Latest-only boards cannot reconstruct any other session, even with a date param.
    if api in LATEST_ONLY:
        return {} if day == today else None
    if api in ARCHIVE_ONLY and day != today:
        return None
    if api.startswith('stockpool_'):
        return {'trade_date': day}
    if api in GRAB_TAIL_TYPE:
        return {'tradeDate': day, 'period': '1', 'type': GRAB_TAIL_TYPE[api]}
    if api.startswith('auction_'):
        params = {'tradeDate': day}
        if api in GRAB_MORNING_TYPE:
            params.update(period='0', type=GRAB_MORNING_TYPE[api])
        return params
    if api in ('lhb_daily', 'lhb_trader_records'):
        return {'date': day}
    if api in ('lhb_branch_stat', 'lhb_stock_stat', 'lhb_institution_track'):
        return {'days': 5}
    return {}


def _code(value):
    match = re.fullmatch(r'(\d{6})(?:\.(?:SH|SZ|BJ))?', str(value or ''), re.I)
    return match.group(1) if match else None


def monitor_code(value):
    """Monitor boards prefix the exchange (sh600000 / bj920186); flows use bare codes."""
    match = re.fullmatch(r'(?:sh|sz|bj)?(\d{6})(?:\.(?:SH|SZ|BJ))?', str(value or ''), re.I)
    return match.group(1) if match else None


MONITOR_APIS = ('monitor_new_high', 'monitor_new_low', 'monitor_turnover_surge',
                'monitor_volume_surge_days', 'monitor_rise_days', 'monitor_fall_days')
FLOW_EXTRA_APIS = ('flow_main_consecutive', 'flow_stock_stage_overview', 'flow_net_inflow_rank')
# 证监会行业/概念板块行情：无日期参数，每行自带源时间戳（2026-12-1515:39:57）。
# 只作同花顺主目录的交叉核验，不进入任何 PANEL_SOURCES 面板，不参与计分。
SECTOR_BOARD_APIS = ('sector_csrc_industry', 'sector_concept_list')
# 基础目录每日16:20更新、无源时间戳；只按收件日归档，绝不当作历史日行情。
SECTOR_CATALOG_APIS = ('sector_index_list', 'sector_primary_list')
FLOW_EXTRA_REQUIRED = {'flow_main_consecutive': ('ts', 'jdjlr'),
                       'flow_stock_stage_overview': ('jlrl3',),
                       'flow_net_inflow_rank': ('jlr',)}


def _verified_monitor(api, rows, day, fetched_at):
    """Latest-only lists must name a single business date. A late receipt is valid
    for retrospective viewing only. Never accept split-date or ambiguous boards."""
    received = quote_time(fetched_at)
    if not received or received.date().isoformat() < day:
        return None
    seen = {}
    for row in rows:
        code = monitor_code(row.get('dm'))
        price = number(row.get('c'))
        if (not code or not str(row.get('mc') or '').strip() or source_date(row.get('t')) != day
                or price is None or price <= 0 or number(row.get('zdf')) is None):
            return None
        if api in ('monitor_new_high', 'monitor_new_low'):
            high, low = number(row.get('h')), number(row.get('l'))
            if high is None or low is None or not 0 < low <= high:
                return None
        elif api == 'monitor_turnover_surge':
            if any((number(row.get(k)) or 0) <= 0 for k in ('v', 'pv')):
                return None
        else:
            days = number(row.get('flday' if api == 'monitor_volume_surge_days' else 'szday'))
            if not days or days < 1 or not days.is_integer():
                return None
        if code in seen and seen[code] != row:
            return None
        seen[code] = row
    return list(seen.values()) or None


def qualified_source(api, payload, day, fetched_at):
    """Reject mismatched dates even when an API accepts a requested historical date."""
    if not payload:
        return None
    if api in SECTOR_BOARD_APIS:
        rows = records(payload)
        rows = [r for r in rows if source_date(r.get('t')) == day and str(r.get('mc') or '').strip()
                and str(r.get('dm') or '').strip() and number(r.get('zdf')) is not None]
        return rows or None
    if api in SECTOR_CATALOG_APIS:
        # 目录行不带日期；收件必须晚于当日16:20发布，且只认收件当日。
        received = quote_time(fetched_at)
        if (received is None or received.date().isoformat() != day
                or received.strftime('%H:%M') < '16:20'):
            return None
        rows = records(payload)
        rows = [r for r in rows if str(r.get('mc') or '').strip()]
        return rows or None
    if api == 'trade_daily_tips':
        # 当日交易提示是单条字典（t=日期，其余为分组文本列表）。
        if not isinstance(payload, dict) or source_date(payload.get('t')) != day:
            return None
        return [payload]
    if api == 'anomaly_emotion_cycle':
        row = emotion_for_date(payload, day)
        return [row] if row and number(row.get('szbl')) is not None else None
    if api == 'auction_one_word_limit':
        if not isinstance(payload, dict) or not isinstance(payload.get('todayList'), list):
            return None
        stamp = payload.get('date') or payload.get('tradeDate')
        if stamp and source_date(stamp) != day:
            return None
        totals = [number(payload.get(k)) for k in ('dtCount','zt1Count','zt2Count')]
        rows = [r for r in records(payload) if _code(r.get('code') or r.get('dm') or r.get('gpdm'))
                and (not (r.get('date') or r.get('time')) or source_date(r.get('date') or r.get('time')) == day)]
        as_of = quote_time(fetched_at)
        zero_after_auction = (as_of is not None and as_of.strftime('%Y-%m-%d %H:%M') >= day + ' 09:27'
                              and not payload['todayList'] and all(n == 0 for n in totals))
        if rows or zero_after_auction:
            return {**payload, 'todayList':rows}
        return None
    rows = dragon_records(payload) if api == 'lhb_daily' else records(payload)
    if api.startswith('stockpool_'):
        # These endpoints are trade_date-bound. The row normally has no date column.
        rows = [r for r in rows if _code(r.get('dm')) and
                (not (r.get('trade_date') or r.get('date')) or source_date(r.get('trade_date') or r.get('date')) == day)]
    elif api == 'lhb_daily':
        rows = [r for r in rows if source_date(r.get('endDate')) == day and _code(r.get('thsCode'))]
    elif api == 'lhb_trader_records':
        rows = [r for r in rows if source_date(r.get('rq')) == day and _code(r.get('gpdm')) and r.get('yyb')]
    elif api == 'lhb_branch_stat':
        rows = [r for r in rows if source_date(r.get('t')) == day and r.get('yybmc')]
    elif api in ('lhb_stock_stat', 'lhb_institution_track', 'lhb_institution_detail'):
        # days=5 rankings carry the session in every row; only that session's rows
        # are panel evidence. The institution detail table spans several sessions.
        rows = [r for r in rows if source_date(r.get('t')) == day and _code(r.get('dm'))]
    elif api == 'auction_morning_sector_pro':
        rows = [r for r in rows if source_date(r.get('date')) == day and r.get('bkName')
                and number(r.get('jjzf')) is not None]
    elif api.startswith('auction_morning_grab_'):
        kind = GRAB_MORNING_TYPE[api]
        rows = [r for r in rows if source_date(r.get('time')) == day and str(r.get('period')) == '0'
                and str(r.get('type')) == kind and _code(r.get('code'))]
    elif api.startswith('auction_tail_grab_'):
        kind = GRAB_TAIL_TYPE[api]
        rows = [r for r in rows if source_date(r.get('time')) == day and str(r.get('period')) == '1'
                and str(r.get('type')) == kind and _code(r.get('code'))]
    elif api in MONITOR_APIS:
        return _verified_monitor(api, rows, day, fetched_at)
    elif api in FLOW_EXTRA_APIS:
        # Every row must carry the session itself; monitor rows are date-only,
        # flow rows use the provider's separator-less 2026-12-1110:18:10 stamp.
        rows = [r for r in rows if source_date(r.get('t')) == day and monitor_code(r.get('dm')) and r.get('mc')
                and all(number(r.get(k)) is not None for k in FLOW_EXTRA_REQUIRED.get(api, ()))]
        if api == 'flow_stock_stage_overview':
            rows = [r for r in rows if any(number(r.get('jlrl'+str(w))) is not None for w in (3, 5, 10, 20, 60))]
    else:
        field = 'zljlr' if api in (CAPITAL_AMOUNT, CAPITAL_RATE) else 'net3'
        rows = [r for r in rows if source_date(r.get('t')) == day and r.get('mc') and
                number(r.get(field, r.get('jlr') if api == CAPITAL_AMOUNT else None)) is not None]
        if api == CAPITAL_RATE:
            rows = [r for r in rows if number(r.get('zljlrl')) is not None]
        if api in (CAPITAL_AMOUNT, CAPITAL_RATE):
            rows = [r for r in rows if _code(r.get('dm'))]
    return rows or None


def _listing(row):
    reason = str(row.get('reason') or '')
    multi = any(s in reason for s in ('连续','期间','累计','三个交易日'))
    buy, sell = number(row.get('buyAmount')), number(row.get('sellAmount'))
    # Compared against same-date, single-listing lhb_stock_stat totals (万元).
    # lhb_daily 301661: 341522997.56 / 10000 agrees with 34152.29.
    net = round(buy-sell, 2) if buy is not None and sell is not None else None
    return dict(reason=reason, window='multi' if multi else 'day', buy_amount=buy, sell_amount=sell,
                net_amount=net, net_buy=max(net,0) if net is not None else None,
                net_sell=max(-net,0) if net is not None else None)


def _seats(rows):
    seats = defaultdict(dict)
    for r in rows:
        code = _code(r.get('gpdm'))
        for side, key in (('buy','mrje'),('sell','mcje')):
            amount = number(r.get(key))
            if amount is None or amount <= 0:
                continue
            # Broker/trader names can repeat within the same disclosure.
            identity = (r['yyb'],str(r.get('sblx','')),amount)
            seats[code, side][identity] = dict(name=r['yyb'], trader=r.get('yzmc'), amount=amount,
                                               listing_type=r.get('sblx'))
    return {key:sorted(v.values(), key=lambda r:-r['amount']) for key,v in seats.items()}


def _lhb(p):
    grouped = {}
    for r in p.get('lhb_daily', []):
        code = _code(r['thsCode'])
        item = grouped.setdefault(code, dict(code=code,name=r.get('name'),listings=[]))
        listing = _listing(r)
        if listing not in item['listings']:
            item['listings'].append(listing)
    seats = _seats(p.get('lhb_trader_records', []))
    items = []
    for code, stock in grouped.items():
        listing = next((r for r in stock['listings'] if r['window']=='day'), stock['listings'][0])
        items.append({**stock, **listing, 'buy_seats':seats.get((code,'buy'),[]),
                      'sell_seats':seats.get((code,'sell'),[])})
    def ranking(key):
        eligible = [r for r in items if r['window']=='day' and (r[key] or 0)>0]
        return sorted(eligible,key=lambda r:(-r[key],r['code']))[:5]
    branches = []
    for r in p.get('lhb_branch_stat', []):
        buy,sell=number(r.get('totalb')),number(r.get('totals'))
        branches.append(dict(name=r['yybmc'],buy_amount=buy*10000 if buy is not None else None,
                             sell_amount=sell*10000 if sell is not None else None,
                             count=number(r.get('count')),as_of=source_date(r['t'])))
    def wan(value):
        amount = number(value)
        return None if amount is None else round(amount * 10000, 2)
    # Session-scoped rows only: the five-day windows are aggregated per stock and
    # never summed across disclosures, matching the branch statistic handling.
    stats = [dict(code=_code(r['dm']),name=r.get('mc'),count=number(r.get('count')),
                  buy_amount=wan(r.get('totalb')),sell_amount=wan(r.get('totals')),
                  net_amount=wan(r.get('netp')),buy_listings=number(r.get('xb')),
                  sell_listings=number(r.get('xs')),as_of=source_date(r['t']))
             for r in p.get('lhb_stock_stat', [])]
    institutions = [dict(code=_code(r['dm']),name=r.get('mc'),
                         buy_amount=wan(r.get('be')),buy_count=number(r.get('bcount')),
                         sell_amount=wan(r.get('se')),sell_count=number(r.get('scount')),
                         net_amount=wan(r.get('ende')),as_of=source_date(r['t']))
                    for r in p.get('lhb_institution_track', [])]
    # Direction is the net of the row's own buy/sell amounts. "buy>0 => 买入"
    # mislabelled rows whose sell side was larger (27/100 in the 2026-12-11 audit).
    def side_of(row):
        buy,sell=number(row.get('buy')),number(row.get('sell'))
        net=(buy or 0)-(sell or 0)
        if net>0: return '买入'
        if net<0: return '卖出'
        return '均衡'
    detail = [dict(code=_code(r['dm']),name=r.get('mc'),side=side_of(r),
                   buy_amount=wan(r.get('buy')),sell_amount=wan(r.get('sell')),as_of=source_date(r['t']))
              for r in p.get('lhb_institution_detail', [])]
    return dict(items=items,top_buy=ranking('net_buy'),top_sell=ranking('net_sell'),
                branches=branches,branch_window_days=5,stock_stats=stats,
                institutions=institutions,institution_detail=detail,
                stat_window_days=5,money_unit='元',
                seat_scope='同股同日公开游资营业部记录，覆盖部分席位；不按上榜原因拆分。')


def _rank(rows, field):
    rows.sort(key=lambda r:(-r[field], r.get('code',''), r['name']))
    for i,r in enumerate(rows,1):
        r['rank']=i
    return rows


def stock_amount_ranking(rows, stock_source):
    by_code=defaultdict(list)
    for row in rows:
        raw_time=str(row.get('t',''))
        observed=quote_time(raw_time[:10]+'T'+raw_time[10:].lstrip(' T'))
        by_code[_code(row['dm'])].append(dict(code=_code(row['dm']),name=row['mc'],
            net_inflow=number(row.get('zljlr',row.get('jlr'))),window_days=1,change_pct=number(row.get('zdf')),
            source_api=stock_source,source_at=observed.isoformat() if observed else None,
            main_net_rate=number(row.get('zljlrl'))))
    stocks=[]
    conflicts=[]
    quote_conflicts=[]
    for code, candidates in by_code.items():
        last=max((r['source_at'] or '' for r in candidates))
        latest=[r for r in candidates if (r['source_at'] or '')==last]
        if len({(r['net_inflow'],r['main_net_rate']) for r in latest})>1:
            conflicts.append(code)
            continue
        selected=latest[0]
        if len({r['change_pct'] for r in latest})>1:
            selected['change_pct']=None
            quote_conflicts.append(code)
        stocks.append(selected)
    ranking=dict(source_api=stock_source,order_by='net_inflow',
                 origin_order_by='main_net_rate' if stock_source==CAPITAL_RATE else 'net_inflow',
                 raw_rows=len(rows),unique_codes=len(by_code),duplicate_rows=len(rows)-len(by_code),
                 conflict_codes=sorted(conflicts),quote_conflict_codes=sorted(quote_conflicts),
                 row_count=len(stocks),complete=False,batch_complete=False,amount_unit='元',rate_unit='%',
                 source_at=max((r['source_at'] for r in stocks if r['source_at']),default=None))
    return _rank(stocks,'net_inflow'),ranking


def stock_ranking_gaps(source, ranking):
    gaps=[]
    if ranking['conflict_codes']:
        gaps.append(source+'：同刻主力净额或比率冲突，排除 '+', '.join(ranking['conflict_codes']))
    if ranking['quote_conflict_codes']:
        gaps.append(source+'：同刻涨跌幅冲突，该字段暂缺 '+', '.join(ranking['quote_conflict_codes']))
    return gaps


def _flow(p, stock_source):
    sectors = []
    for api,kind in (('flow_sector_map','concept'),('flow_csrc_industry','industry')):
        for r in p.get(api,[]):
            sectors.append(dict(code=r.get('dm'),name=r['mc'],kind=kind,window_days=3,
                                net_inflow=number(r['net3']),change_pct=number(r.get('ac3'))))
    stocks,ranking=stock_amount_ranking(p.get(stock_source,[]),stock_source)
    def yuan(v):
        amount = number(v)
        return None if amount is None else round(amount * 10000, 2)
    return dict(sectors=_rank(sectors,'net_inflow'),stocks=stocks,money_unit='元',stock_ranking=ranking)


GRAB_FIELDS = {'auction_change':'qczf', 'order_amount':'qcwtje', 'turnover':'qccje', 'open_amount':'openAmt'}


def _grab_ranks(p, apis, prefix):
    """Merge the four rankings of one auction phase into one row per stock."""
    grabs = {}
    for api in apis:
        for i,r in enumerate(p.get(api,[]),1):
            code = _code(r['code'])
            item = grabs.setdefault(code,dict(code=code,name=r.get('name')))
            item.setdefault(prefix+api.rsplit('_',1)[-1], i)
            for field,key in GRAB_FIELDS.items():
                if item.get(field) is None:
                    item[field] = number(r.get(key))
    for item in grabs.values():
        for api in apis:
            item.setdefault(prefix+api.rsplit('_',1)[-1], None)
    return list(grabs.values())


def _auction(p):
    sectors = []
    for r in p.get('auction_morning_sector_pro',[]):
        sectors.append(dict(code=r.get('bkCode'),name=r['bkName'],auction_change=number(r['jjzf']),
                            members=number(r.get('members')),up=number(r.get('szjs')),down=number(r.get('xdjs'))))
    morning = _grab_ranks(p, ('auction_morning_grab_amount','auction_morning_grab_turnover',
                              'auction_morning_grab_open','auction_morning_grab_change'), 'morning_')
    for item in morning:
        # Legacy keys keep the existing two ranking tabs working.
        item['rank_amount'] = item.pop('morning_amount')
        item['rank_change'] = item.pop('morning_change')
        item['rank_turnover'] = item.pop('morning_turnover')
        item['rank_open'] = item.pop('morning_open')
    tail = _grab_ranks(p, ('auction_tail_grab_amount','auction_tail_grab_turnover',
                           'auction_tail_grab_close','auction_tail_grab_change'), 'tail_')
    # The close list ranks by price priority, not by any amount field. Keep the
    # upstream row order as the ranking so no invented sort key is published.
    close_list = []
    for i,r in enumerate(p.get('auction_tail_grab_close',[]),1):
        close_list.append(dict(code=_code(r['code']),name=r.get('name'),rank=i,
                               auction_change=number(r.get('qczf')),turnover=number(r.get('qccje')),
                               order_amount=number(r.get('qcwtje')),open_amount=number(r.get('openAmt'))))
    word = p.get('auction_one_word_limit',{})
    one_word = [{**r,'code':_code(r.get('code') or r.get('dm') or r.get('gpdm')),'name':r.get('name') or r.get('mc') or r.get('gpmc')}
                for r in word.get('todayList',[])]
    return dict(sectors=sectors,grabs=morning,tail_grabs=tail,tail_close=close_list,one_word_limit=one_word,
                one_word_counts={k:number(word.get(k)) for k in ('dtCount','zt1Count','zt2Count')},
                money_unit='元')


def _mood(p):
    row = next(iter(p.get('anomaly_emotion_cycle',[])),{})
    emotion = dict(value=number(row.get('szbl')),value_label='上涨家数占比（%）',
                   phase=row.get('phase'),cycle_no=row.get('cycle_no'),limit_up_count=number(row.get('ztjs')),
                   broken_count=number(row.get('zbjs')),success_rate=number(row.get('dbcgl')),
                   height=number(row.get('zxgd')),consecutive_count=number(row.get('lbjs')))
    def pool(api):
        return [dict(code=_code(r['dm']), name=r.get('mc') or r.get('Mc'), change_pct=number(r.get('zf')),
                     price=number(r.get('p')), sector=r.get('hy'),limit_height=number(r.get('lbc',r.get('Lbc'))),
                     first_limit=r.get('fbt'),turnover=number(r.get('cje')),
                     turnover_rate=number(r.get('hs')), seal_amount=number(r.get('zj')),
                     broken_count=number(r.get('zbc')), streak=r.get('tj'))
                for r in p.get(api,[])]
    def down(api):
        # 跌停池：跌停时间用 lbt，封单金额用 fba，连板数用 lbc。
        return [dict(code=_code(r['dm']), name=r.get('mc') or r.get('Mc'), change_pct=number(r.get('zf')),
                     price=number(r.get('p')), sector=r.get('hy'), limit_height=number(r.get('lbc',r.get('Lbc'))),
                     first_limit=r.get('lbt'), turnover=number(r.get('cje')),
                     turnover_rate=number(r.get('hs')), seal_amount=number(r.get('fba')),
                     broken_count=number(r.get('zbc')), streak=r.get('tj'))
                for r in p.get(api,[])]
    return dict(emotion=emotion,limit_up=pool('stockpool_limit_up'),
                limit_down=down('stockpool_limit_down'),
                broken=pool('stockpool_broken_board'),strong=pool('stockpool_strong'))


def _monitor_rows(rows, extra=()):
    out = []
    for r in rows:
        item = dict(code=monitor_code(r['dm']), name=r.get('mc'), price=number(r.get('c')),
                    change_pct=number(r.get('zdf')), turnover_rate=number(r.get('hs')),
                    source_api_time=str(r.get('t') or '')[:10])
        for field, key in extra:
            item[field] = number(r.get(key))
        out.append(item)
    return out


def _monitor(p):
    """Date-scoped monitor boards. v/pv/zjl are provider share counts, not yuan;
    they are exposed as ratios only. No amount is invented from them."""
    extremes = []
    for api, tag in (('monitor_new_high', 'high'), ('monitor_new_low', 'low')):
        rows = _monitor_rows(p.get(api, []), (('change5', 'zdf5'), ('change10', 'zdf10'), ('change20', 'zdf20')))
        for src, r in zip(p.get(api, []), rows):
            r['extreme'] = tag
            r['high'], r['low'] = number(src.get('h')), number(src.get('l'))
        extremes.extend(rows)
    surge = _monitor_rows(p.get('monitor_turnover_surge', []))
    for src, item in zip(p.get('monitor_turnover_surge', []), surge):
        v, pv = number(src.get('v')), number(src.get('pv'))
        # zjf is the percentage change in shares (e.g. 2312.64%), not a
        # multiplier. Keep the vendor field untouched in the source receipt.
        ratio = v / pv if v is not None and pv and pv > 0 else None
        item.update(volume_ratio=ratio, volume_change_pct=(ratio-1)*100 if ratio is not None else None)
        item['volume'], item['prior_volume'] = v, pv
        item['volume_delta'] = v - pv if v is not None and pv is not None else None
    streak = []
    for api, tag in (('monitor_rise_days', 'rise'), ('monitor_fall_days', 'fall')):
        rows = _monitor_rows(p.get(api, []), (('streak_days', 'szday'), ('streak_change', 'pzdf')))
        for r in rows:
            r['streak'] = tag
        streak.extend(rows)
    volume_days = _monitor_rows(p.get('monitor_volume_surge_days', []),
                                (('surge_days', 'flday'), ('period_change', 'pzdf'), ('period_turnover', 'phs')))
    return dict(new_extremes=extremes, turnover_surge=surge, volume_surge_days=volume_days,
                day_streaks=streak, share_unit='股', rate_unit='%')


def _flow_extra(p):
    consecutive = [dict(code=monitor_code(r['dm']), name=r.get('mc'), price=number(r.get('zxj')),
                        days=number(r.get('ts')), period_change=number(r.get('jdzdf')),
                        period_turnover=number(r.get('jdhsl')), net_inflow=number(r.get('jdjlr')),
                        net_rate=number(r.get('jdjlrl')), main_net_inflow=number(r.get('zljlr')))
                   for r in p.get('flow_main_consecutive', [])]
    consecutive.sort(key=lambda r: (-(r['days'] or 0), -(r['net_inflow'] or 0), r['code']))
    for i, r in enumerate(consecutive, 1):
        r['rank'] = i
    stages = [dict(code=monitor_code(r['dm']), name=r.get('mc'), price=number(r.get('zxj')),
                   change_pct=number(r.get('zdf')), turnover_rate=number(r.get('hsl')),
                   **{'net_rate_' + str(w): number(r.get('jlrl' + str(w))) for w in (3, 5, 10, 20, 60)})
              for r in p.get('flow_stock_stage_overview', [])]
    stages.sort(key=lambda r: (-(r['net_rate_3'] if r['net_rate_3'] is not None else float('-inf')), r['code']))
    for i, r in enumerate(stages, 1):
        r['rank'] = i
    # jlr/lrzj/lczj are already yuan (verified against flow_main_inflow_rank scale).
    inflow = [dict(code=monitor_code(r['dm']), name=r.get('mc'), price=number(r.get('zxj')),
                   change_pct=number(r.get('zdf')), turnover_rate=number(r.get('hsl')),
                   turnover=number(r.get('cje')), outflow=number(r.get('lczj')), inflow=number(r.get('lrzj')),
                   net_inflow=number(r.get('jlr')), net_rate=number(r.get('jlrl')))
              for r in p.get('flow_net_inflow_rank', [])]
    inflow.sort(key=lambda r: (-(r['net_inflow'] if r['net_inflow'] is not None else float('-inf')), r['code']))
    for i, r in enumerate(inflow, 1):
        r['rank'] = i
    return dict(consecutive_inflow=consecutive, stage_overview=stages, net_inflow_rank=inflow,
                flow_extra_unit='元')


def build_panel(name, day, payloads, updated_at, *, intraday=False):
    sources = panel_sources(name,intraday)
    gaps = [f'{api}：缺少 {day} 的可核验数据' for api in sources if api not in payloads]
    builders = {'lhb-daily':_lhb, 'auction-review':_auction, 'mood-snapshot':_mood,
                'intraday-monitor':_monitor}
    if name=='capital-flow':
        stock_source=CAPITAL_RATE if intraday or (CAPITAL_AMOUNT not in payloads and CAPITAL_RATE in payloads) else CAPITAL_AMOUNT
        result=_flow(payloads,stock_source)
        result.update(_flow_extra(payloads))
        ranking=result['stock_ranking']
        gaps.extend(stock_ranking_gaps(stock_source,ranking))
    else:
        result=builders[name](payloads)
    if name=='auction-review' and any(r['members'] is None for r in result['sectors']):
        gaps.append('auction_morning_sector_pro：源表提供上涨、下跌家数，未提供成分总数')
    if name=='mood-snapshot' and 'anomaly_emotion_cycle' in payloads:
        missing = [k for k in ('phase','cycle_no') if result['emotion'][k] is None]
        if missing:
            gaps.append('anomaly_emotion_cycle：源表未提供 '+', '.join(missing))
    status = 'missing' if not payloads else 'partial' if gaps else 'ready'
    message = '该交易日没有可核验的来源数据' if status=='missing' else None
    return dict(day=day,updated_at=updated_at,status=status,reason=message,gaps=gaps,**result)
