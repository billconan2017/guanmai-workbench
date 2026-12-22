"""Run the user-requested real-market drill and the three-session data gate, on exchange days."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

import psycopg2

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = Path.home()/'.local/share/guanmai/research/receipts'
SH = ZoneInfo('Asia/Shanghai')


def atomic(path, data):
    tmp = path.with_suffix('.pending')
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2))
    tmp.replace(path)


def publish_table(report, target):
    sys.path.insert(0, str(ROOT / 'backend'))
    from app.services.data_quality_gate import buildGateRows, gate_csv
    tmp = target.with_suffix('.pending')
    tmp.write_text(gate_csv(buildGateRows(report['days'])), encoding='utf-8-sig')
    tmp.replace(target)


def run(action, day):
    from app.liangmai.parsing import source_date
    sock=str(Path.home()/'.local/share/guanmai/postgres/socket')
    with psycopg2.connect(host=sock,port=55440,user=os.environ.get('PG_USER') or os.environ['USER'],dbname='postgres',options='-c default_transaction_read_only=on') as c,c.cursor() as cur:
        cur.execute("""SELECT payload FROM wb_evidence WHERE api='basic_trade_calendar' AND status='ready'
                      ORDER BY fetched_at DESC LIMIT 2""")
        dates={date for row in cur for value in row[0] if (date:=source_date(value))}
    if day not in dates:
        if dates and min(dates)<=day<=max(dates):return
        raise RuntimeError('交易日历未覆盖验收日期')
    drills=EVIDENCE/'断流演练'
    drills.mkdir(parents=True,exist_ok=True,mode=0o700)
    env={**os.environ,'PYTHONPATH':str(ROOT/'backend'),'PG_HOST':sock,'PG_PORT':'55440','PG_USER':os.environ.get('PG_USER') or os.environ['USER'],'PG_DATABASE':'postgres'}
    if action=='gate':
        dest=EVIDENCE/'三日门槛.json'
        subprocess.run([sys.executable,ROOT/'tools/audit_data_gate.py','--day',day,'--output',dest,'--drill-dir',drills,'--publish'],
                       cwd=ROOT,env=env,check=True)
        data=json.loads(dest.read_bytes())
        publish_table(data,EVIDENCE/'三日门槛表.csv')
        history=EVIDENCE/'逐日验收'
        history.mkdir(exist_ok=True)
        atomic(history/(day+'.json'),{k:v for k,v in data.items() if k!='details'})
        return
    folder=drills/'实盘'/day
    folder.mkdir(parents=True,exist_ok=True)
    saved=folder/(day+'.json')
    if saved.exists():
        old=json.loads(saved.read_bytes())
        if old.get('remote_recovery_verified') and all(old.get('checks',{}).values()):return
    # Keep all raw status samples and PNGs of the earlier controlled replay.
    receipt=drills/(day+'.json')
    if receipt.exists():
        prior=json.loads(receipt.read_bytes())
        if prior.get('recovery_source')=='recorded_provider_packet':
            atomic(drills/(day+'-原包回放.json'),prior)
    with (folder/'演练执行.log').open('a') as log:
        result=subprocess.run([sys.executable,ROOT/'tools/drill_feed_outage.py','--day',day,'--live','--output',folder],
                              cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT)
    outcome=(json.loads(saved.read_bytes()) if saved.exists() else
             dict(day=day,recovery_source='live_provider',remote_recovery_verified=False,checks={},
                  reason='未取得可验收的实时基线或新成功回执，见执行日志'))
    outcome.update(exit_code=result.returncode,evidence=str(folder))
    atomic(receipt,outcome)
    if result.returncode:raise SystemExit(result.returncode)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('drill','gate'))
    parser.add_argument('--day',default=datetime.now(SH).date().isoformat())
    args=parser.parse_args()
    run(args.action,args.day)
