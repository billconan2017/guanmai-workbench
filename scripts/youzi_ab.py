"""One-session local source-dependency audit; no gateway calls or ledger writes.

Run as a separate Unix-socket-only service. Baseline inputs are immutable tied
receipts, not a later refresh of a shared dashboard. Full paper state stays in
RAM. Files contain only experiment evidence, never the live balance or orders.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, date, timedelta
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import time

BASE = Path(__file__).resolve().parents[1]
sys.path[:0]=[str(BASE),str(BASE/'backend')]
from scripts import youzi_ab_execution as execution, youzi_ab_minutes as minutes, youzi_ab_panels as panels
from scripts.v9_baseline import connect
from app.services import market_session
from app.services.data_evidence import SH,quote_time
from app.liangmai.parsing import source_date
from app.shadow import store as shadow_store

ARMS=execution.ARMS
ROLLING=execution.ROLLING
EXTRA=('000572','603191','600198','600519')


def publish(path, data):
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as fh:
        json.dump(data,fh,ensure_ascii=False,allow_nan=False,indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(fh.name,path)


def local_db():
    conn=connect()
    conn.set_session(readonly=True,autocommit=True)
    with conn.cursor() as cur:
        cur.execute("SHOW transaction_read_only")
        if cur.fetchone()!=('on',):
            conn.close()
            raise RuntimeError('read_only_required')
        cur.execute("SET statement_timeout='4s'")
        cur.execute("SET lock_timeout='500ms'")
        cur.execute("SET max_parallel_workers_per_gather=0")
    return conn


def calendar(cur,day,now):
    cur.execute("""SELECT payload FROM wb_evidence_history WHERE api='basic_trade_calendar'
        AND trade_date BETWEEN %s AND %s AND fetched_at<=%s AND status='ready'
        ORDER BY trade_date DESC,fetched_at DESC,id DESC LIMIT 1""",
        (day[:4]+'-01-01',day,now))
    row=cur.fetchone()
    return sorted(set(x for r in (row[0] if row else []) if (x:=source_date(r))))


def eligibility(cur,day,now):
    cal=calendar(cur,day,now)
    return market_session.session_state(day,cal)['state'],cal


def seed(cur,day,now):
    # Reject late copies, including a restart after an earlier morning decision.
    if now.strftime('%H:%M')>='09:30':
        return None,'late_start'
    cur.execute('SELECT state FROM wb_sim_account WHERE id=1')
    row=cur.fetchone()
    if not row or not row[0]:
        return None,'account_unavailable'
    book=row[0]
    if book.get('rules',{}).get('version')!=execution.dynamic_entry.VERSION:
        return None,'unknown_version'
    if any(str(x.get('at',''))[:10]>=day for x in book.get('orders',[])):
        return None,'non_opening_state'
    book.pop('prior_account',None)
    return book,'preopen_in_memory'


def second_ledger():
    try:
        _,doc=shadow_store.load()
        return dict(ledger_present=bool(doc.get('ledger')),gate=(doc.get('gate') or {}).get('status'))
    except Exception as exc:
        return dict(ledger_present=None,error=type(exc).__name__)


def summarize(rows):
    good=[x for x in rows if x.get('gate',{}).get('status')=='compared']
    sim=[x for x in good if 'simulation' in x]
    delta=[x for x in good if x['gate']['lost'] or x['gate']['gained']]
    def count(arm):
        # Earlier read-only results lack batch receipts. Count them as
        # missing and carry the corresponding unsupplemented gate forward.
        base='without_youzi' if arm==ROLLING else 'normal'
        series=[x['gate'].get(arm,x['gate'][base]) for x in good]
        if not series:
            return None
        stats=dict(allowed=sum(bool(g['allowed']) for g in series),
                   insufficient=sum(bool(g.get('data_issue')) for g in series),
                   at_least_5000=sum(g['sample']>=5000 for g in series))
        if arm in (ROLLING,'normal_rolling'):
            recovered=[(x,g) for x,g in zip(good,series)
                       if x['gate'][base].get('data_issue') and not g.get('data_issue')]
            stats.update(recovered=len(recovered),
                         recovered_at_least_5000=sum(g['sample']>=5000 for x,g in recovered))
            if arm==ROLLING:
                changed=[x for x,g in recovered if g['allowed']!=x['gate']['normal']['allowed']]
                stats.update(recovered_direction_changes=len(changed),
                             recovered_affected_candidates=len({c for x in changed for c in x['gate']['market_checked']}))
        if arm in ('without_youzi',ROLLING):
            diffs=[(x,g) for x,g in zip(good,series) if g['allowed']!=x['gate']['normal']['allowed']]
            affected=[dict(at=x['at'],codes=x['gate']['market_checked'],lost=not g['allowed'])
                      for x,g in diffs if x['gate']['market_checked']]
            stats.update(direction_changes=len(diffs),
                         changes_with_both_covered=sum(not g.get('data_issue') and
                             not x['gate']['normal'].get('data_issue') for x,g in diffs),
                         opened_vs_normal=sum(bool(g['allowed']) for x,g in diffs),
                         blocked_vs_normal=sum(not g['allowed'] for x,g in diffs),
                         affected_at_gate=affected,affected_rounds=len(affected),
                         affected_candidates=len({c for x in affected for c in x['codes']}),
                         affected_candidate_checks=sum(len(x['codes']) for x in affected))
        return stats
    def no_receipt(x):
        r=x['gate'].get('rolling_evidence',{})
        return r.get('status')!='ok' or not r.get('batches')
    def action(arm):
        present=[x['simulation'][arm] for x in sim if arm in x['simulation']]
        if not present:
            return None
        out=[dict(at=x['at'],**o) for x in sim if arm in x['simulation'] for o in x['simulation'][arm]['actions']]
        return dict(rounds=len(present),actions=out,buys=sum(o['side']=='buy' for o in out),sells=sum(o['side']=='sell' for o in out),
                    exit_blocks=sum(b['stage']=='exit' for s in present for b in s['blocked']),
                    missing_mark_rounds=sum(bool(s['missing_marks']) for s in present))
    return dict(audits=len(rows),matched=len(good),inconclusive=len(rows)-len(good),
        actual_latest=rows[-1].get('actual_cumulative') if rows else None,
        normal=count('normal'),without_youzi=count('without_youzi'),
        no_youzi_rolling=count(ROLLING),normal_rolling=count('normal_rolling'),
        rolling_missing_rounds=sum(no_receipt(x) for x in good),
        rolling_missing_when_needed=sum(no_receipt(x) and bool(x['gate']['without_youzi'].get('data_issue')) for x in good),
        rolling_errors=sum(x['gate'].get('rolling_evidence',{}).get('status')=='error' for x in good),
        rolling_empty_rounds=sum(not no_receipt(x) and not x['gate']['rolling_evidence']['sample_rows'] for x in good),
        rolling_used_rounds=sum(bool(x['gate'].get('rolling_evidence',{}).get('used')) for x in good),
        youzi_present_rounds=sum(bool(x['gate']['normal']['youzi_sample']) for x in good),
        blocked_without=sum(x['gate']['lost'] for x in delta),
        opened_without=sum(x['gate']['gained'] for x in delta),
        affected_at_gate=[dict(at=x['at'],codes=x['gate']['market_checked'],lost=x['gate']['lost'],
                               next_checks=x['gate'].get('next_checks',[]))
                          for x in delta if x['gate']['market_checked']],
        buys_losing_gate=[dict(at=x['at'],codes=x['gate']['actual_bought']) for x in delta
                          if x['gate']['lost'] and x['gate']['actual_bought']],
        paired_simulation_rounds=len(sim),actions={arm:action(arm) for arm in ARMS},
        limits_excluded=sum(x['other_limits_removed'] for x in sim),
        candidate_quote_gaps=sum(x['quoted']<x['requested_quotes'] for x in sim),
        decisions_changed=[dict(at=x['at'],baseline=x['simulation']['normal']['actions'],
            **{a:x['simulation'][a]['actions'] for a in ARMS[1:] if a in x['simulation']})
            for x in sim if any(x['simulation']['normal']['actions']!=x['simulation'][a]['actions']
                                for a in ARMS[1:] if a in x['simulation'])])


def write_summary(root):
    # Separate tick files are idempotent across reconnects. Never count the
    # same audit twice. After restart explicit gaps prevent claims of parity.
    rows=[json.loads(path.read_text()) for path in sorted((root/'rounds').glob('*.json'))]
    frames=[json.loads(path.read_text()) for path in sorted((root/'frames').glob('*.json'))]
    if not frames:
        return
    seen=[x for x in frames if x.get('minutes',{}).get('normal')]
    chart=seen[-1]['minutes'] if seen else None
    others=[x['additional'] for x in frames if x.get('additional',{}).get('normal')]
    extra_peak=max(others,key=lambda a:a['delta_no_youzi']['lost_points'],default=None)
    selection=next((x['auction'] for x in reversed(frames) if 'auction' in x),None)
    def diff(key):
        if not seen:
            return None
        return {name:max(f['minutes'][key][name] for f in seen)
                for name in ('affected_codes','lost_points','changed_close','lost_qty_amount')}
    def stocks(item):
        src=(item.get('flow',{}).get('liangmai',{}).get('intraday') or {}).get('sources',{})
        return [v for k,v in src.items() if k.startswith('flow_main_')]
    stream=[f for f in frames if 'flow' in f and '09:30'<=f['at'][11:16]<'15:01']
    summary=dict(as_of=frames[-1]['at'],mode=frames[-1]['mode'],frame_count=len(frames),
        errors=dict(Counter(e for f in frames for e in f.get('errors',[]))),
        seed=frames[-1]['seed'],shadow=frames[-1].get('shadow'),auction=selection,
        chart=chart,additional_at_peak_loss=extra_peak,peak_loss_without_youzi=diff('delta_no_youzi'),peak_loss_strict=diff('delta_strict'),
        chart_frames=len(seen),frames_with_youzi_points=sum(bool(x['minutes']['youzi_available_points']) for x in seen),
        flow=frames[-1].get('flow'),flow_frames=len(stream),
        lm_stock_flow_fresh_frames=sum(any(v['within_300s'] for v in stocks(f)) for f in stream),
        youzi_stock_flow_fresh_frames=sum(bool(f['flow']['youzi'].get('1min',{}).get('within_120s')) for f in stream),
        execution=summarize(rows),through_0945=summarize([x for x in rows if x['at'][11:16]<='09:45']),
        through_1130=summarize([x for x in rows if x['at'][11:16]<'11:30']),
        through_1000=summarize([x for x in rows if x['at'][11:16]<'10:00']),
        caveat='对齐正式检查时刻。市场闸门可复算。买卖仅为独立模拟，报价取当时本地可验证量脉数据，原始批量成交报价未完整留存。未触发、缺数据与无影响分开。')
    publish(root/'summary.json',summary)
    brief(root,summary)


def brief(root,report):
    actual=report['execution']
    scan=(report['auction'] or {}).get('selection') or {}
    picks={True:'一致',False:'有变化'}.get(scan.get('equal'),'凭据未齐')
    lines=['# 观脉 · 无柚子对照','',
           '历史预演，只核验留档。' if report['mode']=='historical' else '独立只读观察。未关闭正式数据源，未写入交易。',
           '上海时间 '+report['as_of'][:19].replace('T',' '),'',
           '## 竞价与分时','',f'竞价名单对照结果为{picks}。候选终态、短线基准和全市场样本分开计数。']
    for key,name in [('youzi_universe','柚子全市场'),('fuyao_candidates','同花顺候选终态'),('fuyao_benchmark','同花顺短线基准')]:
        item=(report['auction'] or {}).get(key)
        lines.append('- '+name+(' '+str(item['count'])+' 只' if item else ' 暂无可核实的当日收件'))
    chart=report.get('chart')
    if chart:
        lines.extend(['',f"冻结池 {chart['scope']} 只，截至 {chart['through']}，应有 {chart['expected']} 个图表时点。",
          '','| 数据组 | 价格点 | 原生分钟 | 量额齐全 | 缺点 |','|---|---:|---:|---:|---:|'])
        for key,label in zip(ARMS[:3],['正常','去柚子','量脉、同花顺及本地可验证来源']):
            r=chart[key]
            lines.append(f"| {label} | {r['points']} | {r['native']} | {r['qty_amount']} | {r['missing']} |")
        lines+=['',f"去掉柚子后，冻结池单次采样最多减少 {report['peak_loss_without_youzi']['lost_points']} 个价点。价点包括报价快照，不等于完整分钟线。"]
    more=report.get('additional_at_peak_loss')
    if more:
        diff=more['delta_no_youzi']
        lines+=['',f"另查重点股和动态候选，单次采样最多减少 {diff['lost_points']} 个价点。此组可能与冻结池重合，不累加。"]
        for example in diff['examples']:
            if example['missing']:
                lines.append("- "+example['code']+' 缺 '+ '、'.join(example['missing'][:8]))
    lines+=['','## 资金流向','',
        f"盘中采样 {report['flow_frames']} 次。量脉近五分钟有个股资金榜的采样 {report['lm_stock_flow_fresh_frames']} 次。柚子近两分钟有个股分钟资金的采样 {report['youzi_stock_flow_fresh_frames']} 次。两种产品口径不同，双方都缺数据时无法判断替代效果。",'',
        '## 自动买卖','',
        '| 统计范围 | 可复核轮数 | 正常放行 | 去柚子放行 | 去柚子加分批放行 | 分批恢复样本轮数 |','|---|---:|---:|---:|---:|---:|']
    for key,name in [('through_0945','至 09:45'),('through_1000','10 点前'),('through_1130','上午'),('execution','累计')]:
        r=report[key]
        if r['matched']:
            lines.append(f"| {name} | {r['matched']} | {r['normal']['allowed']} | {r['without_youzi']['allowed']} | {r[ROLLING]['allowed']} | {r[ROLLING]['recovered']} |")
    if actual['matched']:
        lines+=['','| 市场检查 | 行情不足 | ≥5000只 | 与正常放行不同 | 双方样本够但方向不同 | 涉及候选轮数 | 涉及候选只数 |',
                '|---|---:|---:|---:|---:|---:|---:|']
        for key,name in [('normal','正常含柚子'),('without_youzi','去柚子'),(ROLLING,'去柚子 + 量脉分批')]:
            m=actual[key]
            lines.append(f"| {name} | {m['insufficient']} | {m['at_least_5000']} | "
                f"{m.get('direction_changes','基准')} | {m.get('changes_with_both_covered','基准')} | "
                f"{m.get('affected_rounds','基准')} | {m.get('affected_candidates','基准')} |")
        lines+=['',"每分钟上限 60 批，每批最多 20 只。仅在去柚子后样本不足时补入当时可核验的量脉分批报价。",
                f"分批凭据缺失 {actual['rolling_missing_rounds']} 轮，含读取异常 {actual['rolling_errors']} 轮。"
                f"另有 {actual['rolling_empty_rounds']} 轮有凭据但没有有效分批报价。"
                f"去柚子后样本不足且无分批凭据 {actual['rolling_missing_when_needed']} 轮。",
                f"分批补入 {actual['rolling_used_rounds']} 轮。恢复到至少 1000 只的 {actual[ROLLING]['recovered']} 轮中，"
                f"{actual[ROLLING]['recovered_at_least_5000']} 轮达到 5000 只，"
                f"{actual[ROLLING]['recovered_direction_changes']} 轮放行结果与正常组不同，"
                f"涉及 {actual[ROLLING]['recovered_affected_candidates']} 只实际到达市场检查的候选。",
                f"若只在正常组和去柚子组都不足时给正常组补入分批报价，正常组仍有 {actual['normal_rolling']['insufficient']} 轮不足。"
                "此项仅作假设对照，不进入模拟账户。"]
    lines+=['',f"核对失败或缺凭据 {actual['inconclusive']} 轮。放行只说明市场条件满足。"]
    if not actual['youzi_present_rounds']:
        lines.append('尚无柚子有效报价参与的市场检查，不能证明去掉柚子没有影响。')
    if actual['paired_simulation_rounds']:
        lines+=['',f"独立模拟 {actual['paired_simulation_rounds']} 轮，{actual['candidate_quote_gaps']} 轮存在个股报价缺口。"]
        for key,name in zip(ARMS,['正常','去柚子','严格组','去柚子加分批']):
            a=actual['actions'][key]
            if a:
                lines.append(f"- {name}共 {a['rounds']} 轮，买入 {a['buys']} 次，卖出 {a['sells']} 次，触发退出但受阻 {a['exit_blocks']} 次")
        lines+=['',report['caveat']]
    else:
        lines.append('此历史预演只复核当时的市场检查，未使用事后账户状态生成成交。' if report['mode']=='historical' else '尚无可比的开盘账户模拟样本。')
    for event in actual['affected_at_gate'][:12]:
        for check in event['next_checks']:
            lines.append(f"- {event['at'][11:19]} {check['code']} 原流程记录为{check['reason']}")
    if report['errors']:
        lines.append('存在未采集项目，见 summary.json 中的 errors。')
    with tempfile.NamedTemporaryFile(mode='w',dir=root,delete=False) as fh:
        fh.write(chr(10).join(lines)+chr(10))
    os.replace(fh.name,root/'对照报告.md')


class Monitor:
    def __init__(self,day,root,*,replay=False):
        self.day=day
        self.root=root
        self.replay=replay
        self.last=0
        self.trial=None
        self.seed=None
        self.watch=[]
        self.cal=[]

    def prepare(self,cur,now):
        status,self.cal=eligibility(cur,self.day,now)
        if status!='open':
            return status
        if self.trial is None:
            if self.replay:
                book,self.seed=None,'historical_gate_only'
            else:
                book,self.seed=seed(cur,self.day,now)
            self.trial=execution.PaperTrial(book)
            self.watch=sorted(execution.held_codes(book)) if book else []
        return status

    def check(self,cur,now):
        if now.date().isoformat()!=self.day:
            raise ValueError('off-session clock')
        status=self.prepare(cur,now)
        if status!='open':
            return status
        hm=now.strftime('%H:%M')
        frame=dict(at=now.isoformat(),mode='historical' if self.replay else 'live_read_only',
                   seed=self.seed,errors=[],shadow=second_ledger() if not self.replay else None)
        try:
            frame.update(panels.sample(cur,self.day,now))
        except Exception as exc:
            frame['errors'].append('panels.'+type(exc).__name__)
        if '09:31'<=hm<='15:01':
            try:
                codes=panels.candidate_codes(cur,self.day,now)
                frame['minutes']=minutes.sample(cur,self.day,now,codes)
                extra=list(dict.fromkeys(self.watch+list(EXTRA)+
                    [s['code'] for s in execution.signals(cur,self.day,now) if s['code'] not in codes]))
                frame['additional']=minutes.sample(cur,self.day,now,extra)
            except Exception as exc:
                frame['errors'].append('minutes.'+type(exc).__name__)
        if hm>='09:30':
            for audit in execution.audit_rounds(cur,self.day,self.last,now):
                path=self.root/'rounds'/('%012d.json'%audit['id'])
                if not path.exists():
                    try:
                        row=self.trial.run(cur,self.day,audit,self.cal)
                    except Exception as exc:
                        frame['errors'].append('execution.'+type(exc).__name__)
                        row=dict(id=audit['id'],at=audit['at'].isoformat(),gate=dict(status='error'),
                                 error=type(exc).__name__)
                    publish(path,row)
                self.last=audit['id']
        publish(self.root/'frames'/f'{now:%H%M%S}.json',frame)
        write_summary(self.root)
        return 'sampled'


def slots(day):
    # Observe the opening one minute after another, then every five minutes.
    # Between captures all actual account audits are replayed in ID order.
    start=datetime.fromisoformat(day).replace(tzinfo=SH)
    for begin,end,step in [(554,601,1),(605,690,5),(691,691,1),(785,900,5),(901,901,1),(940,940,1)]:
        for m in range(begin,end+1,step):
            yield start+timedelta(minutes=m,seconds=12)


def watch(day,root):
    monitor=Monitor(day,root)
    status='waiting'
    conn=None
    try:
        for target in slots(day):
            now=datetime.now(SH)
            if now.date().isoformat()!=day:
                return
            if (now-target).total_seconds()>55:
                continue
            time.sleep(max(0,(target-now).total_seconds()))
            for attempt in range(2):
                now=datetime.now(SH)
                if now.date().isoformat()!=day:
                    return
                try:
                    if conn is None or conn.closed:
                        conn=local_db()
                    with conn.cursor() as cur:
                        status=monitor.check(cur,now)
                    print(now.isoformat(),status,monitor.last,flush=True)
                    if status=='closed':
                        return
                    break
                except Exception as exc:
                    print(now.isoformat(),'sample_failed',type(exc).__name__,flush=True)
                    if conn:
                        conn.close()
                    conn=None
                    time.sleep(2)
        if status not in ('waiting','sampled'):
            raise RuntimeError('no verified session')
    finally:
        if conn:
            conn.close()


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day',required=True,type=date.fromisoformat)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--mode',choices=['watch','rehearse','preflight'],required=True)
    args=parser.parse_args()
    day=args.day.isoformat()
    now=datetime.now(SH)
    root=args.output
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (root/'.session.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.mode=='watch':
            if day!=now.date().isoformat():
                parser.error('watch requires the scheduled Shanghai calendar day')
            watch(day,root)
        elif args.mode=='preflight':
            with closing(local_db()) as db,db.cursor() as cur:
                state,cal=eligibility(cur,day,now)
                print('session',day,state,'read_only',db.readonly,'days',len(cal),'slots',len(list(slots(day))))
                if state!='open':
                    raise RuntimeError('calendar not confirmed')
        else:
            if args.day>=now.date():
                parser.error('rehearsal requires a prior day')
            trial=Monitor(day,root,replay=True)
            with closing(local_db()) as db,db.cursor() as cur:
                for t in ('09:15','09:24','09:26','09:29','09:35','09:45','10:00'):
                    result=trial.check(cur,quote_time(day+' '+t+':12'))
                    print(day,t,result,trial.last,flush=True)
            doc=json.loads((root/'summary.json').read_text())
            print('matched',doc['execution']['matched'],'errors',doc['errors'])
            if doc['errors'] or not doc['execution']['matched']:
                raise RuntimeError('incomplete rehearsal')


if __name__=='__main__':
    main()
