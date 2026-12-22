"""Read-only, receipt-clock forensic replay of the fixed 100-name snapshot check.

Run with the same --sample, --day and --until as check_live_sampling.py.
The optional --baseline is its original sampling-*.json (with adjacent CSV).
No wall-clock shift, sample replacement, retries, price interpolation or new quotes.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

if __package__:
    from . import check_live_sampling as check
else:
    import check_live_sampling as check


def minute(t):
    if t is not None:
        return t.astimezone(check.SH).replace(second=0, microsecond=0)


def clock(t):
    return t.astimezone(check.SH).strftime("%H:%M:%S.%f") if t else ""


def label(t):
    return t.astimezone(check.SH).strftime("%H:%M")


def launch_class(rows):
    """One classification per launch minute. Errors from an extra call stay in attempts."""
    if not rows:
        return 'no_start_receipt'
    if any(q == 'ok' for q in rows):
        return 'ok'
    if len(set(rows)) > 1:
        return 'mixed_non_ok'
    return rows[0]


def index_attempts(rows, cutoff):
    launched, stamped = defaultdict(list), defaultdict(list)
    detail = []
    for eid, start, at, stamp, quality, error, repeat_count, size in rows:
        if not start or not check.in_session(start, cutoff.date()) or not start <= at <= cutoff:
            continue
        detail.append(dict(
            evidence_id=eid, started=clock(start), received=clock(at), watermark=clock(stamp),
            elapsed_s=round((at-start).total_seconds(),3), quality=quality, error=error or '',
            repeated=repeat_count, qualified=size,
            watermark_shift_minutes=int((minute(stamp)-minute(start))/check.MINUTE) if stamp else None,
        ))
        launched[minute(start)].append(detail[-1])
        if quality == 'ok' and stamp:
            stamped[minute(stamp)].append(eid)
    return launched, stamped, detail


def missing_kind(quality, start, wide):
    """Descriptive co-occurrence, never a claim that a launch covered its start minute."""
    if not wide:
        return 'narrow_' + ('started_ok' if start == 'ok' else start)
    for flag in ('repeat','invalid','other_minute'):
        if flag in quality:
            return 'wide_' + flag
    return 'wide_no_matching_observation'


def observations(rows, cutoff):
    arrivals, tags = {}, defaultdict(set)
    for eid, at, batch, watermark, code, slot, stamp, quality in rows:
        if at > cutoff or batch != 'ok':
            continue
        if stamp <= at and minute(stamp) == slot and check.in_session(slot, cutoff.date()):
            key = code, slot
            if quality == 'ok':
                pair = (at, eid, stamp)
                if key not in arrivals or pair < arrivals[key]:
                    arrivals[key] = pair
            else:
                tags[key].add(quality)
        if watermark and minute(watermark) != slot and stamp <= at and quality == 'ok':
            tags[code, minute(watermark)].add('other_minute')
    return arrivals, tags


def diagnose(codes, cutoff, universe, receipts, points, stored, market):
    """Decompose every missing sample under unchanged source-minute 4/5 rules."""
    names = set(universe)
    if not names:
        raise ValueError('截止时点没有可核验的当日名册，无法诊断全市场宽度')
    t0 = cutoff.date()
    starts, packets, attempts = index_attempts(receipts, cutoff)
    arrivals, tags = observations(points, cutoff)
    times = {k:v[0] for k,v in arrivals.items()}
    stats, buckets = check.summarize(codes, cutoff, times, stored, market, names)
    slots = check.slots(t0)[:stats['elapsed_minutes']]
    shift = Counter(r['watermark_shift_minutes'] for r in attempts if r['quality']=='ok')
    reasons, minutes, cells, by_code = Counter(), [], [], {}
    for t in slots:
        launched = starts[t]
        level = launch_class([r['quality'] for r in launched])
        counts = Counter()
        wide = market.get(t,0) >= check.WIDTH
        for c in codes:
            pair = arrivals.get((c,t))
            if c not in names:
                cause='outside_roster'
            elif pair:
                cause='ok'
            else:
                cause=missing_kind(tags.get((c,t),()),level,wide)
            counts[cause] += 1
            by_code[c, label(t)] = cause
            cells.append(dict(code=c, minute=label(t), outcome=cause, stored=stored.get((c,t),'missing'),
                              first_seen=clock(pair[0]) if pair else '', source=clock(pair[2]) if pair else '',
                              evidence_id=pair[1] if pair else None, market_ok=market.get(t,0)))
        reasons.update(counts)
        minutes.append(dict(
            minute=label(t), starts=len(launched), launch=level, errors=' '.join(
                r['error'] for r in launched if r['error']),
            attempted_ids=' '.join(str(r['evidence_id']) for r in launched),
            watermark_ids=' '.join(map(str,packets[t])),
            market_ok=market.get(t,0), valid_samples=counts['ok'],
            missing_samples=len(codes)-counts['ok'], missing_kinds=json.dumps(
                {k:v for k,v in counts.items() if k!='ok'},sort_keys=True),
        ))
    windows = defaultdict(list)
    for b in buckets:
        gaps=b['missing'].split()
        b['missing_evidence']=' '.join(t+'='+by_code[b['code'],t] for t in gaps)
        b['missing_to_four']=max(0,4-b['sampled'])
        b['outcome']=('outside_roster' if not b['in_roster'] else 'complete' if b['complete'] else
                      'under_four_wide_minutes' if b['market_5000_minutes']<4 else 'individual_shortfall')
        windows[b['start']].append(b)
    broad = []
    for start, group in windows.items():
        dist=Counter(r['sampled'] for r in group)
        broad.append(dict(start=start,end=group[0]['end'],market_5000_minutes=group[0]['market_5000_minutes'],
                          complete=sum(r['complete'] for r in group),
                          **{f'samples_{n}':dist[n] for n in range(6)}))
    half = {}
    for k,pred in [('am',lambda row:row['start']<'12'),('pm',lambda row:row['start']>'12')]:
        rows=[r for r in buckets if pred(r)]
        half[k]=check.fraction(sum(r['complete'] for r in rows),len(rows))
    launch_minutes=Counter(r['launch'] for r in minutes)
    missing_market=Counter()
    for r in minutes:
        if r['market_ok'] >= check.WIDTH:
            continue
        # An error preceding a second, successful call is not an all-failed minute.
        tag = r['launch']
        if r['errors'] and tag != 'ok':
            tag += ':'+r['errors']
        missing_market[tag] += 1
    wide_misses = Counter(r['code'] for r in cells if r['outcome'].startswith('wide_'))
    attempt_stats=check.attempt_summary([(t,at,q,e,n) for _,t,at,_,q,e,n,_ in receipts],cutoff)
    return dict(
        version='sampling-diagnosis-v1', day=str(t0), as_of=cutoff.isoformat(),
        codes_sha256=hashlib.sha256('\n'.join(codes).encode()).hexdigest(),
        attempts=attempt_stats, launch_minutes=dict(launch_minutes),
        starts_per_minute=dict(Counter(r['starts'] for r in minutes)),
        ok_watermark_minute_shift={str(k):v for k,v in shift.items()},
        source_minutes_with_ok_packet=sum(bool(packets[t]) for t in slots),
        narrow_minutes_by_launch=dict(missing_market),
        wide_minute_misses_by_code=dict(wide_misses.most_common()),
        sample_minutes_by_evidence=dict(reasons),
        buckets_by_outcome=dict(Counter(b['outcome'] for b in buckets)),
        buckets_by_samples=dict(Counter(b['sampled'] for b in buckets)),
        windows_all_failed=[w['start'] for w in broad if not w['complete']],
        halves=half, **stats,
        caveats=[
            '按沪时源分钟左闭右开，每股每分钟只计最早有效收件，五分钟内至少四个不同源分钟才合格。',
            '起始分钟按 attempted_at 统计截至该时点已有回执的逻辑轮次，同轮可能含备用请求。无起始回执不能直接认定调度器未运行。',
            'market_ok 按名册内已入仓的有效行计，wide 表示该分钟至少 5000 只。个股采样另按逐股原始收件计，不能用填充、校轨、日后补入行情替代。',
            '宽度不足分钟按启动分类。failed 后的错误码仅在该分钟的启动均失败时分列，重复与不合格另记。',
            'narrow_* 仅说明低覆盖与当分钟启动状态同时出现，不能将该次失败直接归于该源分钟。started_ok 仍可能跨分钟或覆盖不足。',
            'wide_* 先查该股该源分钟重复或无效证据，再查水位同分钟的成功批中是否仅在另一分钟见到有效记录，其余不强归因。',
            '当日名册只截至所选截止时间和15:00二者较早者。延迟分档在同一份名册上按历史收件时间重放，不是策略决策时点回测。',
            '四个宽分钟不是单股达标的必要条件。桶原因只作同窗分层，不能当作调度修复后的保证收益或通过率。',
        ]),dict(attempts=attempts,minutes=minutes,cells=cells,buckets=buckets,windows=broad)


def read(conn, codes, cutoff):
    day = cutoff.date()
    with conn.cursor() as c:
        c.execute("""SELECT fetched_at,payload FROM wb_evidence_history
            WHERE api='basic_stock_list' AND trade_date=%s AND status IN ('ready','local')
              AND fetched_at<=%s ORDER BY fetched_at DESC,id DESC LIMIT 1""",
                  (str(day),min(cutoff,check.instant(day,15))))
        row=c.fetchone()
        if not row:
            raise ValueError('截止时点未发现当日可核验的股票名册')
        universe=check.roster(row[1])
        c.execute("""SELECT evidence_id,attempted_at,observed_at,source_at,quality,error_code,
                            repeat_count,qualified_codes FROM wb_feed_receipt
                     WHERE trade_date=%s AND observed_at<=%s ORDER BY attempted_at,evidence_id""",(day,cutoff))
        receipts=c.fetchall()
        c.execute("""SELECT r.evidence_id,r.observed_at,r.quality,r.source_at,
                            o.code,o.minute,o.source_at,o.quality
                     FROM wb_feed_receipt r JOIN wb_feed_observation o USING(evidence_id)
                     WHERE r.trade_date=%s AND o.code=ANY(%s) AND r.observed_at<=%s
                       AND o.source_at<=r.observed_at AND r.quality='ok'""",(day,codes,cutoff))
        points=c.fetchall()
    stored, market, storage = check.storage(conn, day, cutoff, universe, codes)
    report,tables=diagnose(codes,cutoff,universe,receipts,points,stored,market)
    report.update(roster_at=row[0].astimezone(check.SH).isoformat(),roster_count=len(universe),storage=storage)
    return report,tables


def verify(report, tables, baseline):
    expected=json.loads(baseline.read_text(encoding='utf-8-sig'))
    for key in ('day','as_of','codes_sha256','roster_at','roster_count','attempts',
                'sampled_minutes','complete','complete_by_delay_seconds','market_minutes_5000',
                'outside_roster','missing_minutes','storage_quality'):
        if expected[key]!=report[key]:
            raise ValueError('原验收口径不一致 '+key)
    with baseline.with_suffix('.csv').open(encoding='utf-8-sig',newline='') as f:
        raw=list(csv.DictReader(f))
    if len(raw)!=len(tables['buckets']):
        raise ValueError('桶总数与原验收不一致')
    for a,b in zip(raw,tables['buckets']):
        for k,v in a.items():
            if ('' if b[k] is None else str(b[k])) != v:
                raise ValueError(f"原验收桶不一致 {a['code']} {a['start']} {k}")
    return len(raw)


def meter_counts(path, day):
    """Count start permits in the same local meter as AttemptBudget. Never create it."""
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        since = datetime.fromisoformat(db.execute('SELECT since FROM gateway_meter WHERE id=1').fetchone()[0])
        if not since.tzinfo or since > check.instant(day,9,30):
            raise ValueError('计数器未覆盖当日开盘')
        calls = defaultdict(Counter)
        for m,api,n in db.execute("""SELECT minute,api,sum(n) FROM gateway_attempts WHERE day=?
                AND (minute BETWEEN 570 AND 689 OR minute BETWEEN 780 AND 899)
                GROUP BY minute,api""", (day.isoformat(),)):
            calls[f'{m//60:02}:{m%60:02}'][api] = n
        if not calls:
            raise ValueError('该日无盘中计数器记录，不能按零请求处理')
    return since, calls


def add_meter(report, tables, path):
    """The final observed transport of a logical round needn't be the primary."""
    try:
        since,calls = meter_counts(path,date.fromisoformat(report['day']))
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        report['meter'] = dict(status='unverified', reason=type(exc).__name__)
        return
    minutes = tables['minutes']
    for row in minutes:
        by_api = calls.get(row['minute'], Counter())
        primary = by_api['market_snapshot_all']
        standby = by_api['market_quote_all']
        row.update(primary=primary, standby=standby, other=sum(by_api.values())-primary-standby)

    def aggregate(rows):
        no_transport = [r for r in rows if not (r['primary'] or r['standby'])]
        return dict(minutes=len(rows),
                    primary=sum(r['primary'] for r in rows), standby=sum(r['standby'] for r in rows),
                    other=sum(r['other'] for r in rows),
                    primary_minutes=sum(bool(r['primary']) for r in rows),
                    snapshot_minutes=len(rows)-len(no_transport),
                    no_transport=[r['minute'] for r in no_transport],
                    with_transport_no_receipt_start=sum(not r['starts'] and
                        bool(r['primary'] or r['standby']) for r in rows))
    report['meter'] = dict(status='observed', since=since.isoformat(),
                           session=aggregate(minutes),
                           opening=aggregate(minutes[:30]),
                           under_5000=aggregate([r for r in minutes if r['market_ok'] < check.WIDTH]))
    report['caveats'].append(
        '同机计数器统计 HTTP 前发放的主源、备用源及其他实际启动许可。一次逻辑轮可能跨分钟启用备用源，'
        '旧版回执只保留末次 attempted_at。按分钟关联不能还原物理请求与逻辑轮的逐一对应，也不能证明服务端已收到请求。')


def save(directory, report, tables):
    directory.mkdir(parents=True,mode=0o700,exist_ok=True)
    prefix='diagnosis-'+report['day']+'-'+datetime.fromisoformat(report['as_of']).strftime('%H%M%S')
    for name,rows in [*tables.items(),('summary',None)]:
        path=directory/(prefix+'-'+name+('.json' if rows is None else '.csv'))
        with NamedTemporaryFile('w',dir=directory,encoding='utf-8-sig' if rows is not None else 'utf-8',
                                delete=False,newline='') as f:
            try:
                if rows is None:
                    json.dump(report,f,ensure_ascii=False,indent=2)
                elif rows:
                    writer=csv.DictWriter(f,fieldnames=rows[0].keys())
                    writer.writeheader()
                    writer.writerows(rows)
                f.flush()
                os.replace(f.name,path)
            finally:
                Path(f.name).unlink(missing_ok=True)
    return path


def main():
    import psycopg2
    from dotenv import load_dotenv
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day',type=date.fromisoformat,required=True)
    parser.add_argument('--sample',type=Path,required=True)
    parser.add_argument('--until',required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--baseline',type=Path)
    parser.add_argument('--meter',type=Path,help='本机收件进程的 gateway_budget.sqlite3，仅以只读模式访问')
    opt=parser.parse_args()
    cutoff=check.cutoff_for(opt.day,opt.until,datetime.now(check.SH))
    codes=check.validate_sample(json.loads(opt.sample.read_text(encoding='utf-8-sig')))
    load_dotenv(Path(os.environ.get("GUANMAI_CONFIG",Path.home()/".config/guanmai/runtime.env")))
    if 'GUANMAI_STATE' in os.environ:
        os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))
    from app.config import get_settings
    cfg=get_settings()
    with closing(psycopg2.connect(host=cfg.pg_host,port=cfg.pg_port,user=cfg.pg_user,
            password=cfg.pg_password,dbname=cfg.pg_database,options='-c default_transaction_read_only=on -c statement_timeout=30000')) as conn:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        report,tables=read(conn,codes,cutoff)
    if opt.baseline:
        report['verified_original_buckets']=verify(report,tables,opt.baseline)
    state = Path(os.environ.get('GUANMAI_STATE',Path.home()/'.local/share/guanmai/postgres'))
    add_meter(report,tables,opt.meter or state/'gateway_budget.sqlite3')
    print(save(opt.out,report,tables))
    print(json.dumps({k:report[k] for k in ('complete','buckets_by_outcome','launch_minutes',
        'sample_minutes_by_evidence','halves','complete_by_delay_seconds')},ensure_ascii=False))


if __name__=='__main__':
    main()
