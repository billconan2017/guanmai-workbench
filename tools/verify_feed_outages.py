"""Reconstruct full-market outages from dated provider receipts and the real source-minute warehouse."""
import os
import argparse
import json
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
from app.liangmai.parsing import records
from app.services.workbench import code_of

SH = ZoneInfo('Asia/Shanghai')
ONE_MINUTE = timedelta(minutes=1)


def clock(t):
    return t.astimezone(SH).isoformat(timespec='seconds') if t else None


def verify(conn, day, start, stop):
    with conn.cursor() as c:
        c.execute("SELECT payload FROM wb_evidence WHERE trade_date=%s AND api='basic_stock_list'", (str(day),))
        master = {code_of(r) for r in records(c.fetchone()[0])} - {None,''}
        c.execute("""SELECT minute, count(*), max(source_at) FROM v_minute_ok
          WHERE trade_date=%s AND minute BETWEEN %s AND %s AND quality='ok' AND code=ANY(%s)
          GROUP BY minute ORDER BY minute""", (day,start-10*ONE_MINUTE,stop+10*ONE_MINUTE,list(master)))
        coverage = {r[0].astimezone(SH):r[1:] for r in c}
        c.execute("""SELECT fetched_at, status, row_count, CASE WHEN status='error' THEN payload->>'error_code' END
            FROM wb_evidence_history WHERE trade_date=%s AND api='market_snapshot_all'
            AND fetched_at BETWEEN %s AND %s ORDER BY fetched_at,id""",(str(day), start-10*ONE_MINUTE,stop+10*ONE_MINUTE))
        receipts = [dict(at=r[0].astimezone(SH), status=r[1], rows=r[2], code=r[3]) for r in c]
    due = []
    minute = start
    while minute < stop:
        n, at = coverage.get(minute,(0,None))
        due.append(dict(minute=clock(minute),fresh_source_codes=n,latest_quote_at=clock(at)))
        minute += ONE_MINUTE
    failed = []
    segments = []
    prior = None
    def finish(next_ready):
        if not failed:return
        end = min(next_ready or stop,stop)
        start_bound = max(start,prior or failed[0]['at'])
        if end <= start_bound:return
        within = [r for r in failed if start <= r['at'] < stop+ONE_MINUTE]
        if not within:return
        segments.append(dict(start=clock(start_bound),end=clock(end),duration_seconds=round((end-start_bound).total_seconds()),
                             last_success_receipt=clock(prior),first_failed_receipt=clock(failed[0]['at']),
                             last_failed_receipt=clock(failed[-1]['at']),next_success_receipt=clock(next_ready),
                             failures_observed=len(failed),upstream_codes=sorted({r['code'] for r in failed if r['code']})))
    for r in receipts:
        if r['status']=='ready' and r['rows']>0:
            finish(r['at'])
            failed.clear()
            prior=r['at']
        elif r['status']=='error':
            failed.append(r)
    finish(None)
    errors = sorted({k for segment in segments for k in segment['upstream_codes']})
    return dict(start=clock(start),end=clock(stop),duration_seconds=int((stop-start).total_seconds()),
                end_exclusive=True,upstream_error_codes=errors,observed_outages=segments,
                zero_source_minutes=sum(not x['fresh_source_codes'] for x in due),
                minutes_at_least_4500=sum(x['fresh_source_codes']>=4500 for x in due),minutes=due,
                receipts=[dict(r,at=clock(r['at'])) for r in receipts if start-ONE_MINUTE <= r['at'] < stop+2*ONE_MINUTE])


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--day',type=lambda s:datetime.fromisoformat(s).date(),required=True)
    p.add_argument('--window',action='append',required=True,help='HH:MM-HH:MM, Shanghai, exclusive end')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--merge-report',type=Path,help='Existing JSON acceptance report; only replace its gaps array')
    args=p.parse_args()
    def instant(hm):
        return datetime.combine(args.day,time.fromisoformat(hm),SH)
    gaps=[]
    with psycopg2.connect(host=str(Path.home()/'.local/share/guanmai/postgres/socket'),port=55440,user=os.environ.get('PG_USER') or os.environ['USER'],dbname='postgres',
                           options='-c default_transaction_read_only=on -c statement_timeout=20000') as conn:
        for window in args.window:
            if not re.fullmatch(r'\d\d:\d\d-\d\d:\d\d',window):
                p.error('require HH:MM-HH:MM')
            s,e=map(instant,window.split('-'))
            if s>=e:p.error('start must precede end')
            gaps.append(verify(conn,args.day,s,e))
    def write(path,j):
        temp=path.with_suffix('.pending')
        temp.write_text(json.dumps(j,ensure_ascii=False,indent=2))
        temp.replace(path)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    write(args.output, dict(measured_at=clock(datetime.now(SH)),api='market_snapshot_all',
          semantics='窗口按左闭右开；持续秒数指窗口时长。observed_outages 单列前后成功回执夹住的等待时长并裁到窗口；当日收市后不延长。源分钟只计A股名单内有效标的，不能据此反推每秒可交易数。',gaps=gaps))
    if args.merge_report:
        report=json.loads(args.merge_report.read_text())
        report['gaps']=gaps
        write(args.merge_report,report)
    for g in gaps:print(g['start'],g['end'],g['duration_seconds'],g['upstream_error_codes'],g['zero_source_minutes'],g['observed_outages'])
