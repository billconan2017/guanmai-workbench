"""Nine frozen cases, chronological selection, explicit capital and cost assumptions.

Strict mode (--as-of, required for any strict claim) routes every run through
strict_portfolio.strict_simulate: candidates and label bars must be proven
visible at the decision instant, otherwise the run is refused with reasons.
Without --as-of the run is explicitly labelled post-hoc and never publishes a
strict return. The ZIP archive mtime is not a receive receipt.
"""
import argparse,csv,io,json,sys,zipfile,hashlib
from pathlib import Path
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'backend'));sys.path.insert(0,str(ROOT/'scripts'))
from app.services.portfolio_research import simulate
from app.services.strict_portfolio import strict_simulate, post_hoc_simulate
from app.services.strict_replay import StrictReplayError
from expand_strategy_sample import calendar_read


def run_simulate(candidates,bars,cal,start,end,hold,slip=.001,exit_rule=None,*,as_of=None,receipts=None):
    """Single entry gate: as_of present => strict (refuse on insufficient
    evidence); absent => explicitly labelled post-hoc research."""
    if as_of is None:
        return post_hoc_simulate(candidates,bars,cal,start,end,hold,slip,exit_rule)
    return strict_simulate(candidates,bars,cal,start,end,hold,slip,exit_rule,
                           as_of=as_of,bars_receipts=receipts)


def load_inputs():
    source=ROOT/'data/research/market_confirm_v3.json'; raw=json.loads(source.read_bytes())
    variants={'context':'承接＋题材','entry_market':'承接＋市场','context_market':'承接＋题材＋市场'}
    codes={r['code'] for k in variants for r in raw['selected'][k]}; bars={}; errors=[]
    with zipfile.ZipFile('/srv/guanmai/market/stock/A股数据_zip/daily.zip') as z:
        for code in sorted(codes):
            bars[code]={}
            try:
                with z.open(code+'_daily.csv') as f:
                    for r in csv.DictReader(io.TextIOWrapper(f,encoding='utf-8-sig')):
                        day=r['日期'][:10]
                        if '2025-01-01'<=day<='2026-06-30':
                            try:
                                b={k:float(r[n]) for k,n in [('o','开盘'),('h','最高'),('l','最低'),('c','收盘'),('v','成交量')]};b['pc']=b['c']-float(r['涨跌额'])
                                if day in bars[code]: raise ValueError('duplicate date')
                                bars[code][day]=b
                            except (ValueError,KeyError): errors.append({'code':code,'day':day})
            except KeyError: errors.append({'code':code,'error':'missing_archive'})
    cal=calendar_read(ROOT/'data/research/trade_calendar_for_research.json')
    return source,raw,variants,bars,errors,cal

def main(as_of=None,receipts_path=None,out_path=None):
    if as_of is None:
        raise SystemExit('缺少 --as-of：必须提供真实决策截止时间（完整ISO时点，含时区）；研究期末不可替代。')
    try:
        from app.services.strict_replay import parse_asof
        deadline=parse_asof(as_of)
    except ValueError as exc:
        raise SystemExit(f'--as-of 无效：{exc}')
    source,raw,variants,bars,errors,cal=load_inputs();splits=[]
    codes={r['code'] for k in variants for r in raw['selected'][k]}
    receipts=json.loads(Path(receipts_path).read_text()) if receipts_path else None
    refused=[]
    for start,end,label in [('2025-01-01','2025-06-30','训练：2025上半年'),('2025-07-01','2025-12-31','验证：2025下半年'),('2026-01-01','2026-06-30','留后：2026上半年')]:
        rows=[]
        for k,label_v in variants.items():
            for hold in (1,3,5):
                try:
                    normal=run_simulate(raw['selected'][k],bars,cal,start,end,hold,as_of=as_of,receipts=receipts)
                    stress=run_simulate(raw['selected'][k],bars,cal,start,end,hold,.002,as_of=as_of,receipts=receipts)
                except StrictReplayError as exc:
                    refused.append(dict(key=f'{k}_{hold}',segment=label,mode='normal/stress',
                                        rejected=exc.rejected))
                    rows.append(dict(key=f'{k}_{hold}',label=label_v,hold=hold,
                                     normal=None,stress=None,strict_refused=True,
                                     rejected_count=len(exc.rejected)))
                    continue
                rows.append(dict(key=f'{k}_{hold}',label=label_v,hold=hold,normal=normal,stress=stress))
        splits.append(dict(label=label,rows=rows))
    eligible=[r for r in splits[0]['rows'] if r.get('normal') and r['normal']['complete'] and r['stress']['complete'] and r['normal']['closed']>=30 and r['normal']['entry_days']>=20 and r['stress']['return_pct']>0 and r['stress']['max_drawdown_pct']>=-10]
    chosen=max(eligible,key=lambda r:r['stress']['return_pct'])['key'] if eligible else None
    for segment in splits:
        for row in segment['rows']:
            for mode in ('normal','stress'):
                a=row.get(mode)
                if not a: continue
                pnl=[t['pnl'] for t in a['trades']]
                a['without_best_trade_pnl_pct']=round((sum(pnl)-max(pnl))/1000,3) if pnl else None
    def chosen_row(segment):
        r=next(r for r in segment['rows'] if r['key']==chosen)
        return r.get('normal') or {}
    fragile=bool(chosen) and any((chosen_row(segment).get('without_best_trade_pnl_pct') is None or chosen_row(segment)['without_best_trade_pnl_pct'] <= 0) for segment in splits[1:])
    report=dict(version='portfolio-v4',generated_at=datetime.now().astimezone().isoformat(),as_of=deadline.isoformat(),mode='strict',source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),code_sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in [Path(__file__),ROOT/'backend/app/services/portfolio_research.py']},codes=len(codes),archive_errors=errors,splits=splits,training_selection=chosen,automatic_activation=False,decision='训练段没有方案通过资金与风险门槛，维持研究状态。' if not chosen else f'训练段锁定 {chosen}；'+('后段利润依赖最佳一笔，尚未证明稳健。' if fragile else '仍需独立前瞻验证。')+'不自动启用。',rules=['各半年独立10万元起步，最多5只，每只不超过2万元与入场前净值20%，不融资。','每天早盘按冻结候选排名买入；收盘卖出款次日才可再用；同股持仓不重复买入。','买入后第1、3、5个交易日收盘卖出，无法卖出则顺延；跨半年边界的计划不入场。','双边佣金万三、每边最低5元，双边过户费十万分之一、卖出印花税万五，为研究费用假设。','每边滑点0.1%，压力测试0.2%；普通股票100股整手，科创板至少200股，之后按1股增加。','仅训练段选择：完成至少30笔且20个入场日，压力净收益>0、最大回撤不超过10%、无未决仓位或行情问题。'],limitations=['扣除最佳一笔是已完成交易损益的敏感性分析，不重新配置资金，不是删除交易后的账户重跑。','所有历史已反复研究，不是新的独立样本外；历史候选还存在存续、覆盖和当时可得性偏差。','入场采用历史分钟参考价，没有逐笔成交量排队验证，不代表可实际成交。','涨跌停退出使用保守代理规则，未逐日核验ST与特殊上市规则；账户假设有相应板块权限。','缺失行情或复权断点不抹去持仓，而标记未决；此时净值和回撤仅为暂估，不用于方案选择。','费用不是用户券商的实际收费；没有真实下单，不承诺稳定盈利。'])
    # Strict runs never overwrite the exploratory ledger: they publish to a
    # separate as-of-stamped output so the two evidence grades stay isolated.
    out=Path(out_path) if out_path else ROOT/'data/research'/f"portfolio_v4_strict_{deadline.strftime('%Y%m%dT%H%M%S%z')}.json"
    out.parent.mkdir(parents=True,exist_ok=True);out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    archive=out.parent/'portfolio_runs';archive.mkdir(exist_ok=True);(archive/(datetime.now().strftime('%Y%m%dT%H%M%S')+'.json')).write_bytes(out.read_bytes())
    print(json.dumps({'mode':'strict','as_of':deadline.isoformat(),'output':str(out),'selection':chosen,'errors':len(errors),'splits':[{ 'label':s['label'],'rows':[{ 'key':r['key'],**({k:r['normal'][k] for k in ('return_pct','max_drawdown_pct','closed','win_rate','complete','problems')} if r.get('normal') else {'strict_refused':True,'rejected_count':r.get('rejected_count')}),'stress':r['stress']['return_pct'] if r.get('stress') else None} for r in s['rows']]} for s in splits]},ensure_ascii=False,indent=2))
if __name__=='__main__':
    ap=argparse.ArgumentParser(description='组合研究v4：--as-of 为真实决策截止时间，强制；缺参退出。')
    ap.add_argument('--as-of',required=True,help='真实决策截止时间，完整ISO时点含时区，如 2026-06-30T15:35:00+08:00')
    ap.add_argument('--receipts',help='标签K线可信回执 JSON：{code:{day:{first_available_at,origin,revision}}}')
    ap.add_argument('--out',help='严格输出路径（默认 data/research/portfolio_v4_strict_<asof>.json，不覆盖探索账本）')
    args=ap.parse_args()
    main(as_of=args.as_of,receipts_path=args.receipts,out_path=args.out)
