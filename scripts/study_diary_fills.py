"""Counterfactual outcomes, independent stock-days only. No account, order or quote writes."""
import argparse
import csv
from collections import Counter
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path

from app.services.paper_account import RULES, costs
from app.services.diary_validation import HORIZONS, MODES, report_for
from diary_samples import GROUPS

BUDGET = 10_000
MAX_WAIT = 3
PARTICIPATION = .01
FEES = {key:RULES[key] for key in ('commission','min_commission','transfer','sell_stamp','slippage')}
STRESS = {**FEES,'slippage':2*FEES['slippage']}


def valid(row):
    if not row or len(row)!=6 or not all(math.isfinite(n) and n>0 for n in row):
        return False
    op,cl,high,low,_,_=row
    return low<=min(op,cl)<=max(op,cl)<=high


def liquid(bar, qty):
    # Volume is in lots. The participating quantity must be <=1% of this print/bar.
    return min(bar[4]*100,bar[5]/bar[2])*PARTICIPATION>=qty


def sized(upper, code):
    # Use the published upper limit, known before the open, never the future fill.
    qty=int(BUDGET/upper)//100*100
    while qty>0 and upper*qty+costs(upper*qty,'buy',FEES)>BUDGET:
        qty-=100
    return qty if qty>=(200 if code.startswith('688') else 100) else 0


def single_print(row,price):
    return (valid(row) and row[0]==row[1]==row[2]==row[3]==price and
            abs(row[5]-100*row[4]*price)<=100*price+1)


def limits_known(data):
    return all(data.get(k) and math.isfinite(data[k]) for k in ('pc','up','down')) and (
        0<data['down']<data['pc']<data['up'])


def entry(code, signal, data, mode):
    out={}
    if not limits_known(signal) or not valid(signal.get('raw')) or signal['raw'][1]!=signal['up']:
        return '信号收盘待核',out
    if data.get('halt'):
        return '停牌',out
    if not limits_known(data):
        return '缺涨跌停价',out
    raw=data.get('raw')
    if not valid(raw):
        return '缺日线',out
    auction=data['bars'].get('09:30')
    if not single_print(auction,raw[0]) or not data['down']<=raw[0]<=data['up']:
        return '竞价未核',out
    out.update(auction=auction[0],gap=round(100*(auction[0]/data['pc']-1),3),amount=auction[5])
    rank=data.get('rank')
    if rank and rank[1] and rank[2] is not None:
        out['receipt']=rank[0]
        out['match']=(abs(float(rank[1])-auction[5])<=max(1.1,auction[5]*.01)
                      and abs(float(rank[2])-out['gap'])<=.012)
        if not out['match']:
            return '竞价成交额冲突',out
    if mode=='open':
        first=data['bars'].get('09:31')
        bar=data['bars'].get('09:32')
        if not valid(first) or not valid(bar) or any(
                x[2]>min(raw[2],data['up']) or x[3]<max(raw[3],data['down']) for x in (first,bar)):
            return '开盘分钟未核',out
        out['first']=first[1]
        # Use the next minute VWAP after observing a complete 09:31, not a fill at the first tick.
        if first[1]<auction[0]:
            return '首分钟低于竞价',out
    else:
        bar=auction
    if bar[0]>=data['up']:
        return '触涨停不排队',out
    qty=sized(data['up'],code)
    if not qty:
        return '不足起买量',out
    if not liquid(bar,qty):
        return '超成交量上限',out
    price=auction[0]
    if mode=='open':
        vwap=bar[5]/(bar[4]*100)
        if not (bar[4]*100-100)*bar[3]-1<=bar[5]<=(bar[4]*100+100)*bar[2]+1:
            return '量价单位未核',out
        price=round(max(bar[3],min(bar[2],vwap)),4)
        if price>=data['up']:
            return '触涨停不排队',out
    gross=round(price*qty,2)
    out.update(price=price,qty=qty,gross=gross,buy_fee=costs(gross,'buy',FEES))
    return '模拟成交',out


def exits(days, prices, code, start, trade):
    # Do not splice adjusted closes into raw cash flows. A reference-price reset
    # is unresolved, not a loss and not a fictitious dividend.
    last=prices[days[start]][code]['raw'][1]
    events={}
    for k,d in enumerate(days[start+1:start+1+max(HORIZONS)+MAX_WAIT],1):
        data=prices.get(d,{}).get(code,{})
        if data.get('halt'):
            events[k]=(d,'停牌',None)
            continue
        raw=data.get('raw')
        if not limits_known(data) or not valid(raw):
            events[k]=(d,'行情缺口',None)
            break
        if abs(data['pc']-last)>.001:
            events[k]=(d,'除权或参照价变化',None)
            break
        last=raw[1]
        bar=data['bars'].get('15:00')
        if not data['down']<=last<=data['up']:
            events[k]=(d,'收盘异常',None)
            break
        if last<=data['down']:
            events[k]=(d,'跌停',None)
        elif not single_print(bar,last):
            events[k]=(d,'收盘撮合未核',None)
        elif not liquid(bar,trade['qty']):
            events[k]=(d,'收盘容量不足',None)
        else:
            events[k]=(d,'可退出',last)
    results=[]
    for h in HORIZONS:
        why=[]
        for k in range(h,h+MAX_WAIT+1):
            if k not in events:
                reason='未到期' if start+k>=len(days) else '路径中断'
                if events and len(events)<h and events[len(events)][1] in ('除权或参照价变化','行情缺口','收盘异常'):
                    reason=events[len(events)][1]
                why.append(reason)
                break
            d,reason,px=events[k]
            if px is not None:
                gross=round(px*trade['qty'],2)
                fee=costs(gross,'sell',FEES)
                paid=trade['gross']+trade['buy_fee']
                ret=round((gross-fee-paid)*100/paid,5)
                stress=round(100*((gross-costs(gross,'sell',STRESS))/
                                  (trade['gross']+costs(trade['gross'],'buy',STRESS))-1),5)
                results.append(dict(h=h,date=d,delay=k-h,price=px,fee=fee,net=ret,stress=stress,
                                    why='、'.join(why)))
                break
            why.append(reason)
            if reason in ('除权或参照价变化','行情缺口','收盘异常','收盘撮合未核'):
                break
        if len(results)<h:
            results.append(dict(h=h,why='、'.join(why)))
    return results


def run(days, candidates, prices, root, mode, source):
    ix={d:i for i,d in enumerate(days)}
    rows=[]
    with (root/f'{source}-{mode}.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(['组合','信号日','情绪','板数','板块','收件时间','代码','名称','拟买入日','入场判断',
                         '竞价价','竞价幅度%','竞价额','抢筹榜收件','对照一致','首分钟收','买入价','数量','买入费用含滑点']+
                        [f'T+{h} {label}' for h in HORIZONS for label in ('卖出日','价格','费用含滑点','净收益%','双倍滑点%','延后或待核原因')])
        for r in candidates:
            if r['source']!=source:
                continue
            i=ix[r['day']]+1
            if i>=len(days):
                continue
            d=days[i]
            code=r['code']
            status,t=entry(code,prices[r['day']][code],prices[d][code],mode)
            legs=exits(days,prices,code,i,t) if status=='模拟成交' else []
            writer.writerow([GROUPS[r['group']][0],r['day'],r['phase'],r['height'],'、'.join(r['tags']),
                             r['received'],code,r['name'],d,status]+
                            [t.get(k) for k in ('auction','gap','amount','receipt','match','first','price','qty','buy_fee')]+
                            [leg.get(k) for leg in legs for k in ('date','price','fee','net','stress','why')]+
                            (['']*60 if not legs else []))
            row=dict(group=r['group'],day=r['day'],entry=d,code=code,name=r['name'],status=status,
                     height=r['height'],sector='、'.join(r['tags']),**t)
            if legs:
                row['due']=days[i+10] if i+10<len(days) else None
                # Preserve partial outcomes, even for entrants with no valid day-10 exit.
                row['dates']=[x.get('date') for x in legs]
                row['partial']=[x.get('net') for x in legs]
                row['targets']=days[i+1:i+11]
                if all('net' in y for y in legs):
                    row.update(through=max(y['date'] for y in legs),net=[x['net'] for x in legs],
                               stress=[x['stress'] for x in legs],delay=[x['delay'] for x in legs])
                else:
                    row['issue']=next(y['why'] for y in legs if 'net' not in y)
            rows.append(row)
    return rows


def write(path, obj):
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj,ensure_ascii=False,allow_nan=False,separators=(',',':')))
    tmp.replace(path)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--input',required=True,type=Path)
    parser.add_argument('--out',required=True,type=Path)
    args=parser.parse_args()
    root=args.out
    root.mkdir(exist_ok=True,parents=True)
    inputs=(args.input/'input.json').read_bytes()
    raw=json.loads(inputs)
    prices_file=args.input/'prices.json'
    prices=json.loads(prices_file.read_bytes())
    with prices_file.open('rb') as fp:
        fingerprint=hashlib.file_digest(fp,'sha256').hexdigest()
    end=raw['days'][-1]
    meta=dict(end=end,budget=BUDGET,participation=PARTICIPATION,fees=FEES,groups=GROUPS,
              input_hash=hashlib.sha256(inputs).hexdigest(),price_hash=fingerprint,
              created=datetime.now().isoformat(timespec='seconds'))
    for source in ('archive','diary'):
        for mode in MODES:
            rows=run(raw['days'],raw['candidates'],prices,root,mode,source)
            report=dict(meta=meta,source=source,mode=mode,rows=rows)
            print(source,mode,len(rows),Counter(r['status'] for r in rows))
            print('unresolved',Counter(r['issue'] for r in rows if 'issue' in r).most_common(8))
            write(root/f'{source}-{mode}.json',report)
            summary=report_for(report,end)
            write(root/f'{source}-{mode}-summary.json',summary)
            for group in summary['groups']:
                print(group['name'],group['signals'],group['filled'],group['common'],
                      [z['mean'] for z in group['curve']])
    write(root/'meta.json',meta)


if __name__=='__main__':
    main()
