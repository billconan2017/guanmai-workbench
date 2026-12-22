"""Evaluate fixed rules on identical mature cohorts; never optimize live entry rules."""
import json
import math
from collections import Counter
from datetime import datetime
from app.services.research import REPORT_DIR
from app.services.data_evidence import SH
from app.services.paper_observer import STRATEGIES

HOLDS=(1,2,3)
POLICY={'minimum_common_samples':30,'minimum_entry_days':20,'minimum_profit_factor':1.2,
        'scope':'项目研究门槛，不是市场通用保证；满足后仍需独立前瞻验证，不自动修改交易规则'}

def finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)

def wilson(wins,n):
    if not n:return None
    z=1.96;p=wins/n;den=1+z*z/n
    center=(p+z*z/(2*n))/den;half=z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))/den
    return [round((center-half)*100,1),round((center+half)*100,1)]

def metrics(values):
    n=len(values);wins=[v for v in values if v>0];losses=[v for v in values if v<0]
    avg_win=sum(wins)/len(wins) if wins else None
    avg_loss=-sum(losses)/len(losses) if losses else None
    payoff=avg_win/avg_loss if avg_win is not None and avg_loss else None
    return {'count':n,'wins':len(wins),'losses':len(losses),'flat':n-len(wins)-len(losses),
            'win_rate':round(len(wins)/n*100,2) if n else None,'win_interval':wilson(len(wins),n),
            'mean_net_pct':round(sum(values)/n,3) if n else None,
            'payoff_ratio':round(payoff,3) if payoff is not None else None,
            'profit_factor':round(sum(wins)/-sum(losses),3) if losses else None,
            'break_even_win_rate':round(100/(1+payoff),2) if payoff is not None else None,
            'worst_trade_pct':min(values) if n else None,'portfolio_drawdown':None}

def assess(raw,name,origin):
    trades=raw.get('trades',[]);valid=[];unique=[];excluded=Counter();seen=set()
    for t in trades:
        key=(t.get('signal_date'),t.get('code'))
        if key in seen:excluded['duplicate']+=1;continue
        seen.add(key);unique.append(t)
        if t.get('entry_status')!='simulated':
            excluded[t.get('entry_status') or 'unknown']+=1;continue
        paths=t.get('paths',[])
        if any(sum(p.get('hold')==h for p in paths)!=1 for h in HOLDS):excluded['incomplete_paths']+=1;continue
        chosen=[next(p for p in paths if p.get('hold')==h) for h in HOLDS]
        if not all(p.get('status')=='evaluated' and finite(p.get('net_pct')) for p in chosen):
            excluded['unresolved_exit']+=1;continue
        if not all(t.get('signal_date') and p.get('exit_date') and p['exit_date']>t['signal_date'] for p in chosen):
            excluded['invalid_t1']+=1;continue
        valid.append(t)
    days=len({t['signal_date'] for t in valid})
    rows=[{'hold':h,**metrics([next(p['net_pct'] for p in t['paths'] if p['hold']==h) for t in valid])} for h in HOLDS]
    for row in rows:
        individual=[p['net_pct'] for t in unique if t.get('entry_status')=='simulated' and sum(p.get('hold')==row['hold'] for p in t.get('paths',[]))==1 for p in t.get('paths',[]) if p.get('hold')==row['hold'] and p.get('status')=='evaluated' and finite(p.get('net_pct')) and t.get('signal_date') and p.get('exit_date') and p['exit_date']>t['signal_date']]
        row['individual_metrics']=metrics(individual)
        row['individual_count']=len(individual)
        row['individual_mean']=round(sum(individual)/len(individual),3) if individual else None
    reasons=[]
    if len(valid)<POLICY['minimum_common_samples']:reasons.append(f'共同成熟样本 {len(valid)}/30')
    if days<POLICY['minimum_entry_days']:reasons.append(f'入场日期覆盖 {days}/20')
    if not raw.get('complete'):reasons.append('数据更新尚未完成')
    unresolved=sum(v for k,v in excluded.items() if k not in ('not_entered','duplicate','non_prospective'))
    if unresolved:reasons.append(f'{unresolved}个入场或退出样本待核验')
    baseline=rows[0]
    quality=baseline['mean_net_pct'] is not None and baseline['mean_net_pct']>0 and baseline['profit_factor'] is not None and baseline['profit_factor']>=POLICY['minimum_profit_factor']
    if not quality:reasons.append('固定T+1净期望或盈亏结构尚未通过')
    if origin=='historical':reasons.append('事后重建，需独立前瞻验证')
    return {'name':name,'origin':origin,'asof':raw.get('asof'),'generated_at':raw.get('generated_at'),
            'candidates':len(trades),'common_count':len(valid),'entry_days':days,'excluded':dict(excluded),
            'holds':rows,'state':'research_pass' if not reasons else 'collecting' if len(valid)<30 else 'not_qualified',
            'state_label':'研究门槛通过，仍不自动切换' if not reasons else '继续积累 / 核验' if len(valid)<30 else '暂不升级',
            'reasons':reasons,'automatic_activation':False}

def recent_reconstructions(signals):
    output=[]
    for key,name in STRATEGIES.items():
        rows=[s for s in signals if s['strategy']==key]
        trades=[{**s['result'],'signal_date':str(s['trade_date']),'code':s['code']} for s in rows
                if (s.get('result') or {}).get('execution_origin')=='eod_reconstruction']
        dates=sorted({str(s['trade_date']) for s in rows})
        row=assess({'trades':trades,'complete':all(s.get('result') for s in rows),
                    'asof':max((str(s.get('evaluated_at') or '')[:10] for s in rows),default=None)},name+' · 近期盘后重建','reconstructed')
        row.update(signal_count=len(rows),signal_days=len(dates),period_start=dates[0] if dates else None,
                   period_end=dates[-1] if dates else None,entry_time='09:40',automatic_activation=False)
        row['reasons'].append('当日冻结候选＋盘后重建成交；不代表实时成功执行')
        row['state']='collecting';row['state_label']='探索性结果，不能升级实盘'
        output.append(row)
    return output

def kronos_lab():
    """Surface the Kronos fusion lab verdict as evidence only; it never feeds live rules."""
    from app.services.research import REPORT_DIR
    p=REPORT_DIR/'kronos_lab'/'fusion_report.json'
    if not p.is_file():
        return {'available':False,'reason':'尚未产出 Kronos 融合实验报告'}
    try:
        raw=json.loads(p.read_text())
    except (OSError,ValueError):
        return {'available':False,'reason':'Kronos 融合报告不可解析'}
    candidates=[]
    for row in raw.get('holdout_validation') or []:
        c=row.get('candidate') or {};training=row.get('training') or {};validation=row.get('validation') or {}
        candidates.append({'variant':c.get('variant'),'exit':c.get('exit'),
                           'gate':c.get('gate'),'blend':c.get('blend'),'topk':c.get('topk'),
                           'training_count':training.get('count'),'training_mean_net_pct':training.get('mean_net_pct'),
                           'training_win_rate':training.get('win_rate'),'training_profit_factor':training.get('profit_factor'),
                           'validation':{k:validation.get(k) for k in
                                         ('count','mean_net_pct','win_rate','profit_factor','topk_breakdown')}})
    passed=sum(1 for r in candidates if r['validation'].get('count') and (r['validation'].get('mean_net_pct') or 0)>0)
    return {'available':True,'generated_at':raw.get('generated_at'),'version':raw.get('version'),
            'strategy_version':raw.get('strategy_version'),'research_only':bool(raw.get('research_only',True)),
            'candidates':raw.get('candidates'),'evaluated':raw.get('evaluated'),
            'training_grid_size':raw.get('training_grid_size'),'training_qualified':raw.get('training_qualified'),
            'prediction_failures':len(raw.get('prediction_failures') or []),
            'holdout_candidates':candidates,'holdout_passed':passed,
            'conclusion':raw.get('conclusion'),'conclusion_final':raw.get('conclusion_final'),
            'decision':raw.get('decision'),'note':raw.get('note'),
            'automatic_activation':False}

async def report():
    from app.services.paper_observer import report as paper_report
    result=[]
    for filename,name in [('primary_replay.json','主策略 · 前晚精选＋竞价'),('recent_replay.json','对照策略 · 前日热点＋竞价')]:
        p=REPORT_DIR/filename
        raw=json.loads(p.read_text()) if p.exists() else {}
        result.append(assess(raw,name,'historical'))
    paper=await paper_report()
    result[0:0]=recent_reconstructions(paper.get('signals',[]))
    for key,name in STRATEGIES.items():
        trades=[];non_prospective=0
        for s in paper.get('signals',[]):
            if s['strategy']!=key:continue
            r=s.get('result') or {}
            if r.get('execution_origin')!='prospective_confirmed':non_prospective+=1;continue
            trades.append({**r,'signal_date':str(s['trade_date']),'code':s['code']})
        row=assess({'trades':trades,'complete':True},name+' · 前瞻','prospective')
        row['unconfirmed_signals']=non_prospective
        result.append(row)
    return {'as_of':datetime.now(SH).isoformat(),'policy':POLICY,'strategies':result,
            'kronos_lab':kronos_lab(),
            'decision':'现行固定规则继续纸面观察；不根据少量样本的最高胜率自动换策略。',
            'note':'T+1/2/3仅比较三种退出均可评估的相同样本。指标已用原回溯的费用与滑点；盈亏比=平均盈利/平均亏损，盈利因子=正净收益率合计/负净收益率绝对值合计。胜率区间为独立样本假设下Wilson 95%区间，同日与重叠持仓可能相关。尚无组合资金曲线，不能报告账户最大回撤。'}
