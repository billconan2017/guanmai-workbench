"""Independent, prospective paper experiment. Thresholds are hypotheses, not fitted odds."""
from collections import Counter
from datetime import datetime
from app.services.data_evidence import SH, quote_time
from app.services.market_mood import summarize, pool, height
from app.liangmai.parsing import snapshot_records, number

VERSION = 'context-limit-v1'
STRATEGY = 'context_limit_v1'
KEYS = ('market_snapshot_all', 'stockpool_limit_up', 'stockpool_broken_board')


def source_gaps(ev, day, now, close=False):
    gaps = []
    for key in KEYS:
        item = ev.get(key, {})
        stamp = quote_time(item.get('fetched_at'))
        if item.get('status') not in ('ready', 'local') or stamp is None:
            gaps.append(key + ' 缺失')
        elif stamp.date().isoformat() != day or stamp > now:
            gaps.append(key + ' 日期/时间不匹配')
        elif close and stamp.strftime('%H:%M') < '17:10':
            gaps.append(key + ' 尚未盘后采集')
        elif not close and (now - stamp).total_seconds() > 600:
            gaps.append(key + ' 超过10分钟未更新')
    return gaps


def build(rows, ev, previous, day, previous_day, now=None):
    now = now or datetime.now(SH)
    mood = summarize(ev, previous, day, previous_day)
    gaps = source_gaps(ev, day, now, close=True)
    if mood['sample'] < 1000: gaps.append('全市场有效行情不足1000只')
    if mood['state'] == '待核验': gaps.append('市场情绪字段不完整')
    previous_stamp = quote_time(previous.get('stockpool_limit_up', {}).get('fetched_at'))
    if not previous_day or not previous_stamp or previous_stamp.date().isoformat() != previous_day or previous_stamp.strftime('%H:%M') < '17:10' or previous_stamp > now or pool(previous, 'stockpool_limit_up') is None:
        gaps.append('前一交易日盘后涨停池不足，热点延续无法核验')
    regime = mood['state']
    capacity = 12 if regime == '上涨扩散' else 6 if regime == '多空分化' else 0
    if gaps: capacity = 0
    sectors = {s['name']: s for s in mood['sectors']}
    up = pool(ev, 'stockpool_limit_up') or {}
    candidates, decisions = [], []
    for row in rows:
        r = dict(row); code = r['code']; sector = sectors.get(r.get('industry'), {})
        board = height(up.get(code, {})); net = number(r.get('net_amount'))
        reason = None
        if code not in up: reason = '非当日涨停候选'
        elif not code.startswith(('00', '60')) or any(x in str(r.get('name', '')).upper() for x in ('ST', '退')): reason = '非普通主板范围'
        elif (number(r.get('amount')) or 0) < 1e8 or (number(r.get('price')) or 0) <= 0: reason = '流动性或价格不足'
        elif r.get('industry') == '未归类' or (sector.get('count') or 0) < 2: reason = '缺少同板块涨停共振'
        elif sector.get('delta') is None: reason = '板块延续证据不足'
        elif sector['delta'] < 0: reason = '板块涨停家数收缩，暂不追随'
        elif board is None: reason = '连板高度缺失'
        elif board > 3: reason = '超过三板，暂不纳入本组追涨实验'
        elif gaps: reason = '环境证据不足，等待补齐'
        elif not capacity: reason = '市场分歧偏大，停止本组新增观察'
        # LHB only contributes a small, explicit term; missing/conflicting funds score zero.
        parts = {'板块聚集': min(sector.get('count') or 0, 5) * 6,
                 '热点扩散': min(max(sector.get('delta') or 0, 0), 5) * 4,
                 '低位梯队': 20 if board in (1, 2) else 10 if board == 3 else 0,
                 '强势交集': 10 if '强势池' in r.get('reasons', []) else 0,
                 '龙虎榜': 10 if net is not None and net > 0 else -10 if net is not None and net < 0 else 0}
        r.update(context_score=sum(parts.values()), context_parts=parts, board_count=board,
                 sector_delta=sector.get('delta'), sector_limit_count=sector.get('count'))
        decisions.append({'code':code, 'name':r.get('name'), 'selected':False, 'reason':reason, 'score':r['context_score']})
        if reason is None: candidates.append(r)
    candidates.sort(key=lambda r: (-r['context_score'], -(number(r.get('amount')) or 0), r['code']))
    selected=[]; counts=Counter(); by_code={r['code']:r for r in decisions}
    for r in candidates:
        decision=by_code[r['code']]
        if counts[r['industry']] >= 3: decision['reason']='同行业最多3只'
        elif len(selected) >= capacity: decision['reason']='超过本环境观察容量'
        else:
            selected.append(r); counts[r['industry']]+=1
            decision.update(selected=True, reason='环境、板块、梯队通过；等待次日竞价与实时环境复核')
    return {'version':VERSION, 'strategy':STRATEGY, 'mode':'shadow', 'day':day, 'previous_day':previous_day,
            'regime':regime, 'capacity':capacity, 'gaps':gaps, 'rows':selected, 'decisions':decisions,
            'mood':{k:mood[k] for k in ('breadth','seal_rate','continuation_rate','sample')}, 'sectors':mood['sectors'][:8],
            'sources':mood['sources'], 'ready':not gaps,
            'note':'综合模拟实验：扩散最多12只、分化6只、分歧0只；行业最多3只。分值不是胜率，行业聚集不等于题材龙头。旧博主原文仅提炼纪律，不使用陈旧荐股。'}


async def closing_evidence(ev, day, now):
    """Use an original same-day close snapshot if later backfill replaced the latest row."""
    from sqlalchemy import text
    from app.database import engine
    selected = dict(ev)
    keys = KEYS + ('stockpool_strong', 'lhb_daily', 'stockpool_limit_down')
    missing=[]
    for key in keys:
        stamp=quote_time(ev.get(key,{}).get('fetched_at'))
        if not stamp or stamp.date().isoformat()!=day or stamp>now or stamp.strftime('%H:%M')<'17:10':
            selected.pop(key, None)
            missing.append(key)
    if not missing:return selected
    async with engine.connect() as c:
        archived=(await c.execute(text("""SELECT DISTINCT ON (api) api,status,payload,fetched_at
          FROM wb_evidence_history WHERE trade_date=:day AND api=ANY(:keys)
          AND fetched_at<=:now AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date=CAST(:day AS date)
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::time>=time '17:10'
          ORDER BY api,fetched_at DESC,id DESC"""),{'day':day,'keys':missing,'now':now})).mappings().all()
    for item in archived:selected[item['api']]=dict(item)
    return selected


async def prepare(rows, ev, day, now=None):
    from app.services import workbench as wb
    from app.services.research import preparation_rows
    from app.liangmai.parsing import source_date
    now=now or datetime.now(SH)
    calendar=(ev.get('basic_trade_calendar',{}).get('payload') or [])+(ev.get('calendar_previous_year',{}).get('payload') or [])
    previous_day=max((d for x in calendar if (d:=source_date(x)) and d<day), default=None)
    previous=await wb.evidence(previous_day) if previous_day else {}
    current=await closing_evidence(ev,day,now)
    previous=await closing_evidence(previous,previous_day,now) if previous_day else {}
    return build(preparation_rows(current), current, previous, day, previous_day, now)


def auction_candidates(context, auction, day):
    from app.services.recent_replay import choose_candidates
    rows={r['code']:r for r in context.get('rows', [])}
    eligible=choose_candidates(auction, day, set(rows), limit=len(rows))
    # Keep the old eligibility gate; rank qualified names with both context and auction evidence.
    for r in eligible:
        r['context']=rows[r['code']]
        r['combined_score']=round(rows[r['code']]['context_score'] * .6 + r['score'] * .4, 2)
    eligible.sort(key=lambda r:(-r['combined_score'], r['code']))
    return eligible[:min(5, context.get('capacity', 0))]


def live_check(ev, day, now, industry):
    """Recheck the environment at observation time, never using future/closing snapshots."""
    gaps=source_gaps(ev, day, now)
    # Require quote source timestamps, not just a recently fetched stale response.
    fresh=[]
    for r in snapshot_records(ev.get('market_snapshot_all', {}).get('payload')):
        stamp=quote_time(r.get('t'))
        if stamp and stamp.date().isoformat()==day and 0 <= (now-stamp).total_seconds() <= 600:
            fresh.append(r)
    copy={**ev, 'market_snapshot_all':{**ev.get('market_snapshot_all',{}), 'payload':fresh}}
    mood=summarize(copy, {}, day)
    if mood['sample'] < 1000: gaps.append('实时源时间有效的全市场行情不足1000只')
    if gaps or mood['state']=='待核验':
        return {'state':'unknown', 'reason':'；'.join(gaps) or '实时环境字段不全', 'regime':mood['state'], 'observed_at':now.isoformat()}
    if mood['state']=='分歧偏大':
        return {'state':'rejected','reason':'实时市场转弱，本组停止新增模拟入场','regime':mood['state'], 'observed_at':now.isoformat()}
    sector=next((s for s in mood['sectors'] if s['name']==industry), {})
    if not sector.get('count'):
        return {'state':'rejected','reason':'早盘所属板块尚无涨停共振，本组不入场','regime':mood['state'], 'observed_at':now.isoformat()}
    return {'state':'confirmed','reason':'实时市场与板块条件通过，仍须个股承接核验','regime':mood['state'], 'breadth':mood['breadth'], 'seal_rate':mood['seal_rate'], 'sector_count':sector['count']}
