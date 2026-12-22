"""Matched, per-candidate paper scenarios using frozen discovery times and later bars."""
import argparse
import asyncio
from collections import Counter
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
from statistics import mean
import sys
from tempfile import NamedTemporaryFile

from dotenv import dotenv_values
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
BUDGET = 20000


def save(path, value):
    with NamedTemporaryFile(mode='w', dir=path.parent, delete=False, encoding='utf-8') as fh:
        json.dump(value, fh, ensure_ascii=False, separators=(',', ':'))
    os.replace(fh.name, path)


def shares_at(price, cash, costs, rules):
    qty = int(cash / (100 * price)) * 100
    while qty and price * qty + costs(price * qty, 'buy', rules) > cash:
        qty -= 100
    return qty


async def study(start, through):
    from app.database import engine
    from app.liangmai.client import liangmai
    from app.liangmai.parsing import records
    from app.services.market_session import stored_calendar
    from app.services.dynamic_entry import signal
    from app.services.data_evidence import quote_time
    from app.services.paper_account import RULES, costs

    root = ROOT / 'data/research/position_adjustment' / (start + '_' + through)
    raw = root / 'raw'
    raw.mkdir(parents=True, exist_ok=True)
    sessions = sorted(set(d for d in await stored_calendar() if start <= d <= through))
    async with engine.connect() as conn:
        candidates = (await conn.execute(text("""SELECT DISTINCT ON(trade_date,code)
            trade_date,code,study,observed_at,evidence FROM wb_selection_observations
            WHERE trade_date BETWEEN :start AND :end
            AND study IN ('intraday-strength-v1-live','intraday-strength-v1-retained-replay')
            AND (study='intraday-strength-v1-live' OR NOT EXISTS(
              SELECT 1 FROM wb_selection_observations l WHERE l.trade_date=wb_selection_observations.trade_date
              AND l.study='intraday-strength-v1-live'))
            ORDER BY trade_date,code,study"""),{'start':start,'end':through})).mappings().all()
    await liangmai.connect()
    try:
        for code in sorted({r['code'] for r in candidates if r['trade_date'] in sessions[:-2]}):
            path = raw / (code + '.json')
            if path.exists():
                continue
            bars = await liangmai.call('kline_history',dict(full_code=code,interval='5',cq='n',
                st=start.replace('-','')+'093000',et=through.replace('-','')+'150000',lt=len(sessions)*48))
            limits = await liangmai.call('kline_stop_price_history',dict(full_code=code,
                st=start.replace('-',''),et=through.replace('-',''),lt=len(sessions)))
            if bars.get('ok') and limits.get('ok') and records(bars.get('data')) and records(limits.get('data')):
                save(path,dict(bars=records(bars['data']),limits=records(limits['data'])))
    finally:
        await liangmai.close()
        await engine.dispose()

    groups, skipped = {}, Counter()
    rows = []
    for row in candidates:
        day = row['trade_date']
        if day not in sessions[:-2]:
            skipped['T+2尚未成熟'] += 1
            continue
        next_day, exit_day = sessions[sessions.index(day)+1:sessions.index(day)+3]
        path = raw/(row['code']+'.json')
        if not path.exists():
            skipped['缺少历史接口数据'] += 1
            continue
        pack = json.loads(path.read_text())
        bars = {b['t']: b for b in pack['bars']}
        limits = {b['t']: b for b in pack['limits']}
        if any(d not in limits for d in (day,next_day,exit_day)):
            skipped['缺少当日涨跌停价'] += 1
            continue
        def valid_bar(bar):
            return (bar and bar.get('v',0)>0 and not bar.get('sf') and
                    0<bar['l']<=min(bar['o'],bar['c'])<=max(bar['o'],bar['c'])<=bar['h'])
        def tradeable(bar, price):
            if not valid_bar(bar) or bar['h']==bar['l']:
                return False
            band = limits[bar['t'][:10]]
            return band['l'] < price < band['h'] and bar['l'] <= price <= bar['h']
        # Exclude discontinuous price bases. No assumptions about dividends or share conversions.
        if any(not (closing := bars.get(d+' 15:00:00')) or not (opening := bars.get(n+' 09:35:00'))
               or abs(closing['c']-opening['pc']) > .005 for d,n in ((day,next_day),(next_day,exit_day))):
            skipped['跨日价格基准待核验'] += 1
            continue
        observed = row['observed_at']
        morning = sorted((b for t,b in bars.items() if t[:10]==day and t[11:]<='11:30:00'),key=lambda b:b['t'])
        entry = setup = None
        for i, bar in enumerate(morning):
            stamp = quote_time(bar['t'])
            if stamp-timedelta(minutes=5)<observed or stamp.strftime('%H:%M')>='11:30':
                continue
            gate = signal(morning[:i+1],stamp)
            if gate.get('state') != 'confirmed':
                continue
            following = bars.get((stamp+timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S'))
            if not following:
                continue
            px = following['o']
            if not tradeable(following,px) or not .99<=px/bar['c']<=1.01:
                continue
            day_base = morning[0].get('pc') if morning[0]['t'][11:]=='09:35:00' else None
            if not day_base or not 1 < px/day_base < 1.08:
                continue
            entry, setup, entered = px, gate['setup'], following['t']
            break
        if not entry:
            skipped['无可用确认买点'] += 1
            continue
        qty = shares_at(entry,BUDGET/2,costs,RULES)
        if not qty:
            skipped['半仓不足一手'] += 1
            continue
        check = bars.get(next_day+' 10:00:00')
        action = bars.get(next_day+' 10:05:00')
        exit_bar = bars.get(exit_day+' 14:55:00')
        if not exit_bar or not tradeable(exit_bar,exit_bar['o']):
            skipped['计划退出窗口不可核验'] += 1
            continue
        if not valid_bar(check) or not action:
            skipped['缺少次日观察窗口'] += 1
            continue
        cost = entry*qty+costs(entry*qty,'buy',RULES)
        net = lambda p,n: round(p*n-costs(p*n,'sell',RULES),2) if n else 0
        exit_price = exit_bar['o']
        pnl = net(exit_price,qty)-cost
        result = dict(day=day,code=row['code'],name=row['evidence']['name'],source=row['study'],
                      signal_at=observed.isoformat(),entry_bar_end=entered,setup=setup,entry=entry,qty=qty,
                      check_day=next_day,check_price=check['c'],action_price=action['o'],exit_day=exit_day,
                      exit_price=exit_price,hold_pnl=round(pnl,2),change_pnl=round(pnl,2),action='持有')
        if tradeable(action,action['o']):
            if check['c']>=entry*1.02:
                add = shares_at(action['o'], BUDGET-cost,costs,RULES)
                if add:
                    gross=action['o']*add
                    result.update(action='强势加仓',changed_shares=add,change_pnl=round(
                        net(exit_price,qty+add)-cost-gross-costs(gross,'buy',RULES),2))
            elif check['c']<=entry*.98:
                cut = qty//200*100
                if cut:
                    result.update(action='弱势减仓',changed_shares=cut,change_pnl=round(
                        net(action['o'],cut)+net(exit_price,qty-cut)-cost,2))
        rows.append(result)
    for key in ['全部','持有','强势加仓','弱势减仓']:
        subset = [r for r in rows if key=='全部' or r['action']==key]
        if subset:
            groups[key]=dict(n=len(subset),base_positive=sum(r['hold_pnl']>0 for r in subset),
                             change_positive=sum(r['change_pnl']>0 for r in subset),
                             hold_mean_pct=mean(r['hold_pnl']/BUDGET*100 for r in subset),
                             change_mean_pct=mean(r['change_pnl']/BUDGET*100 for r in subset))
    result=dict(start=start,through=through,registered=len(candidates),budget=BUDGET,
                basis='每个案例独立分配2万元、首笔一半；分母为2万元，闲置现金计入。无组合仓位或资金竞争。优先当天真实登记，其余交易日使用当时快照重建。',
                rules=dict(entry='入池后首根完整回踩转强或平台突破，下一根5分钟线开价且偏离确认价≤1%，当日涨幅0%至8%之间。',
                           rebalance='次日10:00收线相对成本价达到+2%以余资加，达到−2%按整手减半；下一根线开价执行。',
                           exit='第二个后续交易日14:50开价退出全部，新增股份已过T+1。',fees={k:RULES[k] for k in
                              ('commission','min_commission','transfer','slippage','sell_stamp')}),
                limitations=['有效5分钟成交价格仅近似成交，缺少逐笔盘口、实时市场与板块准入以及组合账户限制。'
                             ,'相同匹配样本排除涨跌停边界、单价K线及无法核验按时退出等情况，可能产生选择偏差。'],
                excluded=dict(skipped),groups=groups,rows=rows)
    save(root/'report.json',result)
    print(json.dumps({k:v for k,v in result.items() if k!='rows'},ensure_ascii=False), flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('start',type=date.fromisoformat)
    parser.add_argument('through',type=date.fromisoformat)
    args=parser.parse_args()
    config=dotenv_values(Path.home()/'.config/guanmai/runtime.env')
    os.environ.update({k:v for k,v in config.items() if v is not None})
    os.environ.update(PG_HOST=str(Path(os.environ['GUANMAI_STATE'])/'socket'),PG_PASSWORD='')
    asyncio.run(study(args.start.isoformat(),args.through.isoformat()))
