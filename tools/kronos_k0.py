"""Offline K0 audit. --check only reads metadata. --run never imports or writes trading code."""
import argparse
import csv
from datetime import datetime
import hashlib
import importlib.util
import json
from math import isfinite
import os
from pathlib import Path
import random
import sys
from time import perf_counter
from zoneinfo import ZoneInfo

from kronos_k0_data import BOARDS, Prices, calendar, dated, industries, limit_up_observation, listings, p1_gate, universe
from kronos_k0_metrics import analyze, market_regime

ENV=Path.home()/'.local/share/guanmai/kronos-venv'
MODEL_CODE=Path('/opt/Kronos')
HF=Path.home()/'.cache/huggingface/hub'
WEIGHTS={k:HF/('models--NeoQuasar--'+k)/'snapshots'/rev for k,rev in (
    ('Kronos-base','2b554741eca47781b64468546e77fef3e85130e6'),
    ('Kronos-Tokenizer-base','0e0117387f39004a9016484a186a908917e22426'))}
OUTPUT=Path.home()/'.local/share/guanmai/research/kronos'
SEED=20261210
START,END='2025-01-02','2026-09-17'
FEATURES=['open','high','low','close','volume','amount']


def paths_at(day):
    return dict(st=dated(day,'ST股票列表_每日更新','ST股票列表'),suspension=dated(day,'停复牌_每日更新','每日停复牌'),
                universe=dated(day,'涨跌停价格_每日更新','每日涨跌停价格'),
                industries=BOARDS/'板块成分_通达信'/day[:7]/('板块成分_TDX_'+day.replace('-','')+'.zip'),
                industry_names=BOARDS/'增量数据/板块信息_通达信'/day[:7]/(day+'.csv'))


def data_gate_reason(days, today):
    sessions = sorted(d for d in days if d <= today)[-3:]
    if len(sessions) != 3:
        return 'S5 数据门槛缺少三个已知交易日'
    root = Path(os.environ.get('GUANMAI_GATE_ROOT', Path.home()/'.local/share/guanmai/warehouse/data_quality_gate'))
    try:
        check = json.loads((root/(sessions[-1]+'.json')).read_bytes())
        if (check['anchor'] == sessions[-1] and check['three_days_pass'] is True
                and check['passing_days'] == 3 and sorted(d['day'] for d in check['days']) == sessions):
            return None
    except (OSError, TypeError, ValueError, KeyError):
        pass
    return 'S5 数据门槛尚未连续三个交易日通过，研究冻结'


def inputs():
    days=calendar()
    evidence,reasons=p1_gate()
    frozen = data_gate_reason(days, datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat())
    if frozen:
        reasons.append(frozen)
    cuts=[d for d in days if START<=d<=END][::20]
    gaps={d:[k for k,p in paths_at(d).items() if not p.is_file()] for d in cuts}
    missing_risk=[d for d,k in gaps.items() if set(k)&{'st','suspension','universe'}]
    if len(missing_risk)==len(cuts):
        reasons.append('所有切点均缺当日风险或股票范围文件')
    for name,p in WEIGHTS.items():
        if any(not (p/f).is_file() for f in ('config.json','model.safetensors')):
            reasons.append('缺少完整离线权重：'+name)
    limit_counts={d:limit_up_observation(d) for d in cuts}
    coverage={k:sum(k not in absent for absent in gaps.values()) for k in paths_at(cuts[0])}
    coverage['limit_up']=sum(v['count'] is not None for v in limit_counts.values())
    return days,cuts,dict(p1=evidence,source_coverage=coverage,blocked_reasons=reasons,session_count=sum(START<=d<=END for d in days),
        cuts=cuts,ineligible_cuts=missing_risk,samples_requested=len(cuts)*300,source_file_gaps=gaps,
        limit_up_archive=limit_counts,
        hardware_timing='尚未推理；按门槛上限，6300×(5日、10日各一次)×0.5秒约105分钟，另计读取与绘图。')


def write_json(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+'\n')


def seed(*parts):
    return int.from_bytes(hashlib.sha256(str((SEED,*parts)).encode()).digest()[:4],'big')


def load_runtime():
    if Path(sys.prefix)!=ENV:
        raise RuntimeError('K0必须使用独立的kronos_venv')
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1')
    sys.path.insert(0,str(MODEL_CODE))
    # The native upstream implementation needs only the installed pure-Python einops.
    # Load that package alone: adding all user-site packages could switch torch builds.
    if importlib.util.find_spec('einops') is None:
        lib=Path.home()/'.local/lib/python3.12/site-packages/einops'
        spec=importlib.util.spec_from_file_location('einops',lib/'__init__.py',submodule_search_locations=[str(lib)])
        if not spec or not (lib/'__init__.py').is_file():
            raise RuntimeError('独立环境缺少einops，本机也没有可只读加载的同版本Python包')
        mod=importlib.util.module_from_spec(spec)
        sys.modules['einops']=mod
        spec.loader.exec_module(mod)
    import torch
    from model import Kronos,KronosTokenizer,KronosPredictor
    if not torch.cuda.is_available():
        raise RuntimeError('CUDA不可用')
    torch.cuda.reset_peak_memory_stats()
    model=Kronos.from_pretrained(str(WEIGHTS['Kronos-base']),local_files_only=True).eval()
    tokenizer=KronosTokenizer.from_pretrained(str(WEIGHTS['Kronos-Tokenizer-base']),local_files_only=True).eval()
    return torch,KronosPredictor(model,tokenizer,device='cuda:0',max_context=512)


def predict(torch,predictor,group,days,day,horizon,tag):
    import pandas as pd
    dfs=[pd.DataFrame(values,columns=FEATURES) for _,_,values in group]
    history=[pd.Series(pd.to_datetime(stamps)) for _,stamps,_ in group]
    i=days.index(day)
    future=days[i+1:i+horizon+1]
    if len(future)!=horizon:
        raise ValueError('交易日历不足')
    stamps=[pd.Series(pd.to_datetime(future)) for _ in group]
    torch.manual_seed(seed(day,horizon,tag))
    torch.cuda.synchronize()
    before=perf_counter()
    with torch.inference_mode():
        out=predictor.predict_batch(dfs,history,stamps,pred_len=horizon,sample_count=5,verbose=False)
    torch.cuda.synchronize()
    seconds=perf_counter()-before
    if len(out)!=len(group):
        raise ValueError('模型批次行数不符')
    paths=[df['close'].tolist() for df in out]
    if any(len(path)!=horizon or not all(isfinite(v) and v>0 for v in path) for path in paths):
        raise ValueError('模型返回缺少有效预测价格')
    return future,paths,seconds


def benchmark(torch,predictor,group,days,day,log):
    result={}
    for horizon in (5,10):
        for b in (1,8,16):
            if len(group)<b:
                continue
            timings=[]
            for trial in range(4):
                _,_,elapsed=predict(torch,predictor,group[:b],days,day,horizon,('bench',b,trial))
                log.append(dict(kind='benchmark',horizon=horizon,batch=b,warmup=trial==0,seconds=elapsed,
                                per_symbol=elapsed/b,peak_reserved_mib=torch.cuda.max_memory_reserved()/2**20))
                if trial:
                    timings.append(elapsed/b)
            result[horizon,b]=max(timings)
    return result


def plot(sample,path):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    fig,ax=plt.subplots(figsize=(7,3.6),layout='constrained')
    x=range(len(sample['prediction'])+1)
    close=sample['close']
    for values,label,color in ((sample['prediction'],'Kronos','#3865bd'),(sample['actual'],'Actual','#cb6931')):
        ax.plot(x,[0,*[(v/close-1)*100 if v is not None else None for v in values]],marker='o',label=label,color=color)
    ax.axhline(0,color='#aaa',linewidth=.8)
    ax.set(xlabel='Exchange sessions after cutoff',ylabel='Return (%)',
           title=f"{sample['code']}   {sample['day']}   {sample['horizon']} sessions")
    ax.legend()
    fig.savefig(path,dpi=140)
    plt.close(fig)


def publish_factors(out,records):
    # Only the predicted 5-session return is exposed. Labels stay in offline research files.
    import tempfile
    by_day={}
    for r in records:
        if r['horizon']==5 and isfinite(r['predicted']):
            by_day.setdefault(r['day'],{})[r['code'].split('.')[0]]=r['predicted']
    for day,items in by_day.items():
        folder=out/'factors'
        folder.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile('w',dir=folder,delete=False) as f:
            tmp=Path(f.name)
            json.dump(dict(day=day,status='ready',kind='retrospective',built_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),items=items),f,allow_nan=False)
        os.replace(tmp,folder/(day+'.json'))


def save_results(out,summary,records,failures,times,samples):
    write_json(out/'metrics.json',summary)
    write_json(out/'耗时与显存.json',times)
    with (out/'失败样本.csv').open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=['day','code','stage','reason'])
        writer.writeheader()
        writer.writerows(failures)
    with (out/'逐股验证.csv').open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=['day','code','horizon','predicted','actual','industry','regime'])
        writer.writeheader()
        writer.writerows(records)
    if len(samples)>0:
        for i,sample in enumerate(sorted(samples,key=lambda s:seed('plot',s['day'],s['code'],s['horizon']))[:10],1):
            plot(sample,out/f"预测对照-{i:02d}-{sample['code']}.png")
    report=['# Kronos K0 离线验证','',f"结论　{summary['validation']}",'',
            f"指定切点 {len(summary['input']['cuts'])} 个，成功计分 {len(records)} 个股次·期限，失败记录 {len(failures)} 条。",
            '样本按切点从当日符合条件的A股固定种子抽取，每次300只。获知未来标签后不替换入选股。',
            '输入价格以切点为前复权基准，成交量与成交额取当日原始值。按交易日历取第5和第10日收盘评估。',
            '各切点等权。Top20%超额相对同切点样本等权平均。持平作为独立方向。分组边界同分按比例分配。']
    report += ['','|期限|平均Rank IC|t|正IC占比|方向命中率|底 / 中 / 高组收益|高组超额|',
               '|--:|--:|--:|--:|--:|--:|--:|']
    def fmt(v,pct=False):
        return '缺失' if v is None else f'{v:.2%}' if pct else f'{v:.4f}'
    for h,res in summary.get('horizons',{}).items():
        report.append(f"|{h}日|{fmt(res['ic'])}|{fmt(res['t'])}|{fmt(res['positive_fraction'],True)}|"
                      +f"{fmt(res['direction_accuracy'],True)}|"+' / '.join(fmt(res[k],True) for k in ('bottom','middle','top'))+f"|{fmt(res['top_excess'],True)}|")
    report+=['','实测显存取 PyTorch CUDA 峰值保留量，性能门槛取预热后3次中最高的每股耗时。'
                '原生基础模型的预训练截止日期尚无本地证明。行业、市场状态与缺失计数见 metrics.json。']
    report+=['',*summary['input']['blocked_reasons']]
    (out/'kronos-k0-报告.md').write_text('\n'.join(report)+'\n')


def run(days,cuts,pre,out):
    if pre['blocked_reasons']:
        summary=dict(status='blocked',validation='数据前置未满足，K0未运行',input=pre)
        # A transient prerequisite failure must never erase a completed historical result.
        if (out/'metrics.json').exists() and json.loads((out/'metrics.json').read_text()).get('status') not in ('blocked','runtime_error'):
            write_json(out/'最近前置核验.json',summary)
        else:
            save_results(out,summary,[],[],[],[])
        return 2
    now=datetime.now(ZoneInfo('Asia/Shanghai'))
    if now.date().isoformat() in days and '09:00'<=now.strftime('%H:%M')<'15:01':
        raise RuntimeError('正式K0仅允许非交易时段执行')
    torch,predictor=load_runtime()
    master=listings()
    prices=Prices()
    records,failures,timings,examples=[],[],[],[]
    exclusions={}
    bench={}
    try:
        for day in cuts:
            if day in pre['ineligible_cuts']:
                failures.append(dict(day=day,code='',stage='universe',reason='缺少当日股票范围、风险或停复牌原始文件'))
                continue
            inds=industries(day)
            regime=market_regime(pre['limit_up_archive'][day]['count'])
            eligible,excluded=universe(day,master)
            exclusions[day]={'eligible':len(eligible),**excluded}
            rng=random.Random(seed('sample',day))
            choices=rng.sample(eligible,min(len(eligible),300))
            group=[]
            for code in choices:
                try:
                    stamps,values=prices.features(code,day)
                    group.append((code,stamps,values))
                except (ValueError,OSError) as e:
                    failures.append(dict(day=day,code=code,stage='features',reason=str(e)))
            if not bench and len(group)>=16:
                bench=benchmark(torch,predictor,group,days,day,timings)
            for h in (5,10):
                for start in range(0,len(group),16):
                    batch=group[start:start+16]
                    try:
                        future,paths,seconds=predict(torch,predictor,batch,days,day,h,start)
                    except (RuntimeError,ValueError) as e:
                        failures.extend(dict(day=day,code=v[0],stage=f'predict_{h}',reason=str(e)) for v in batch)
                        continue
                    timings.append(dict(kind='evaluation',cut=day,horizon=h,batch=len(batch),seconds=seconds,
                                        peak_reserved_mib=torch.cuda.max_memory_reserved()/2**20))
                    # Eligibility and predictions are frozen before reading any realized path.
                    for (code,_,values),path in zip(batch,paths):
                        try:
                            actual=prices.actual_path(code,day,future)
                        except ValueError as e:
                            failures.append(dict(day=day,code=code,stage=f'label_{h}',reason=str(e)))
                            continue
                        close=values[-1][3]
                        records.append(dict(day=day,code=code,horizon=h,predicted=path[-1]/close-1,
                            actual=actual[-1]/close-1,industry=inds.get(code),regime=regime))
                        examples.append(dict(day=day,code=code,horizon=h,close=close,prediction=path,actual=actual))
    finally:
        prices.close()
    peak=torch.cuda.max_memory_reserved()/2**30
    summary=analyze(records,bench,peak,cuts)
    summary.update(input=pre,exclusions=exclusions,peak_reserved_gib=peak,
                   peak_allocated_gib=torch.cuda.max_memory_allocated()/2**30,
                   batch_max_seconds_per_symbol={f'{h}d_b{b}':v for (h,b),v in bench.items()},
                   model_paths={n:str(p) for n,p in WEIGHTS.items()},seed=SEED,
                   runtime={'torch':torch.__version__,'gpu':torch.cuda.get_device_name(0)},
                   status='evaluated' if summary['complete'] else 'incomplete')
    save_results(out,summary,records,failures,timings,examples)
    publish_factors(out,records)
    return 0 if summary['pass_k0'] else 3


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check',action='store_true')
    mode.add_argument('--run',action='store_true')
    parser.add_argument('--output',type=Path,default=OUTPUT)
    opts=parser.parse_args()
    days,cuts,pre=inputs()
    if opts.check:
        print(json.dumps(pre,ensure_ascii=False,indent=2))
        return 2 if pre['blocked_reasons'] else 0
    opts.output.mkdir(parents=True,exist_ok=True)
    try:
        return run(days,cuts,pre,opts.output)
    except (RuntimeError,OSError,ValueError,ImportError) as exc:
        write_json(opts.output/'运行错误.json',dict(status='runtime_error',reason=str(exc),input=pre))
        print(str(exc),file=sys.stderr)
        return 4


if __name__=='__main__':
    raise SystemExit(main())
