"""Schedule only exchange-session samples; keep read metadata separate from the EOD partition."""
from datetime import datetime,timedelta
import json
import re

from app.services.data_evidence import SH
from .period_store import _replacement
from .store import _write_lock

INTERVALS={'mood-snapshot':180,'capital-flow':300,'intraday-monitor':600}
RETRY_SECONDS=60
# Transient transport failures (and legacy rate-limit receipts) deserve a paced
# retry between scheduled slots instead of waiting for the next 3/5-minute window.
RETRY_CODES={'429','network_error','timeout','transport_error','deadline_exceeded','snapshot_cooldown'}

OPENING_PRIORITY={
    'mood-snapshot':('stockpool_limit_up','stockpool_broken_board','stockpool_strong','anomaly_emotion_cycle','stockpool_limit_down'),
    'capital-flow':('flow_sector_map','flow_main_inflow_rate_rank','flow_csrc_industry',
                    'flow_main_consecutive','flow_stock_stage_overview','flow_net_inflow_rank'),
    'intraday-monitor':('monitor_new_high','monitor_turnover_surge','monitor_rise_days','monitor_new_low',
                        'monitor_volume_surge_days','monitor_fall_days'),
}

def opening(at):
    return at.weekday()<5 and '09:31'<=at.strftime('%H:%M')<'10:00'

def opening_budget(at):
    from app.liangmai.client import liangmai
    return liangmai._attempt_budget.capacity(at)

def choose_opening(name,at,current,attempted,budget):
    # Rotate only if the panels really are down to one remaining start.
    names=OPENING_PRIORITY[name]
    preferred={0:'mood-snapshot',1:'capital-flow',2:'intraday-monitor'}[at.minute%3]
    available=budget.get('panel_available',budget['available'])
    if available<=0 or (available==1 and name!=preferred):
        return set()
    def rank(api):
        val=current.get(api)
        stamp=datetime.fromisoformat(val[1]) if val else None
        if stamp and reusable_source(name,at,stamp):
            return (2,stamp.isoformat(),names.index(api))
        return (1 if val else 0,attempted.get(api,''),names.index(api))
    needed=[api for api in sorted(names,key=rank) if rank(api)[0]!=2]
    return set(needed[:available])

def scheduled_slot(name,at):
    if name not in INTERVALS or at.weekday()>=5:
        return None
    minute=at.hour*60+at.minute
    for start,end in ((571,690),(781,899)):
        if start<=minute<=end and (minute-start)%(INTERVALS[name]//60)==0:
            return at.replace(second=0,microsecond=0)
    return None

def session_minutes(at):
    if at.weekday()>=5:
        return False
    minute=at.hour*60+at.minute
    return any(start<=minute<=end for start,end in ((571,690),(781,899)))

def retry_slot(name,at,entry):
    """One paced retry per minute for failed sources; scheduled slots always win."""
    if name not in INTERVALS or not session_minutes(at) or opening(at):
        return None
    slot=at.replace(second=0,microsecond=0)
    if scheduled_slot(name,slot):
        # The cron tick for this slot already owns the round; don't double-fire.
        return None
    if not (entry.get('retry_sources') or any('429' in v for v in entry.get('errors',{}).values() if isinstance(v,str))):
        return None
    try:
        last=datetime.fromisoformat(entry.get('attempt_at',''))
    except ValueError:
        return slot
    if (slot-last.replace(second=0,microsecond=0)).total_seconds()<RETRY_SECONDS:
        return None
    return slot

def reusable_source(name,now,received):
    # A 10:31 response received at 10:31:16 belongs to the 10:31 slot. Counting
    # 300 seconds from HTTP completion would skip the scheduled 10:36 refresh.
    if (now-received).total_seconds()>=INTERVALS[name]:
        return False
    slot=scheduled_slot(name,now)
    if slot is None:
        return True
    prior_slot=slot-timedelta(seconds=INTERVALS[name])
    return received.replace(second=0,microsecond=0)>prior_slot


def next_in(name,now,day,*,retry=False):
    if name not in INTERVALS or day!=now.date().isoformat() or now.weekday()>=5:
        return None
    at=now.replace(second=0,microsecond=0)+timedelta(minutes=1)
    if retry and opening(at):
        seconds={'mood-snapshot':1,'capital-flow':4,'intraday-monitor':7}[name]
        return max(0,int((at.replace(second=seconds)-now).total_seconds()))
    if retry and session_minutes(at):
        # A pending retry wakes at the next minute boundary, not the next slot.
        return max(0,int((at-now).total_seconds()))
    while at.hour<15:
        if scheduled_slot(name,at):
            return max(0,int((at-now).total_seconds()))
        at+=timedelta(minutes=1)
    return None

def read_latest(root,day):
    try:
        data=json.loads((root/day/'intraday/latest.json').read_bytes())
        return data if isinstance(data,dict) else {}
    except (FileNotFoundError,ValueError):
        return {}

def update_latest(root,day,name,fields):
    path=root/day/'intraday/latest.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    with _write_lock(path.with_suffix('.lock')):
        data=read_latest(root,day)
        record=data.setdefault(name,{})
        if fields['attempt_at']<record.get('attempt_at',''):
            return
        record.update(fields)
        # Keep provider failures and real trigger times traceable even after the pointer advances.
        slot=datetime.fromisoformat(fields['attempt_at']).strftime('%H%M')
        receipt=path.parent/slot/(name+'-attempt.json')
        receipt.parent.mkdir(exist_ok=True)
        with _replacement(receipt) as out:
            out.write(json.dumps(fields,ensure_ascii=False).encode())
        with _replacement(path) as out:
            out.write(json.dumps(data,ensure_ascii=False).encode())

def row_time(row):
    for key in ('t','source_at','quote_at','trade_time','time','tradeDate','trade_date','date'):
        raw=str(row.get(key) or '')
        m=re.fullmatch(r'(\d{4}-\d{2}-\d{2})[ T]?(\d\d:\d\d)(:\d\d)?(?:\.\d+)?(?:\+08:00)?',raw)
        if m:
            try:return datetime.fromisoformat(m[1]+'T'+m[2]+(m[3] or ':00')).replace(tzinfo=SH)
            except ValueError:continue
    return None


def as_of_rows(rows,received):
    if not rows or not isinstance(rows,list):
        return rows
    valid=[r for r in rows if (stamp:=row_time(r)) is None or stamp<=received]
    return valid or None


def source_time(api,rows,received,day):
    # An explicit market print wins; a dated-only pool identifies its verified receipt clock.
    stamps=[stamp for r in rows if (stamp:=row_time(r)) and stamp.date().isoformat()==day]
    if stamps:
        return max(stamps),'source'
    return received,'receipt'

def window(kind,at,now,name,day,*,retry=False):
    age=None if not at else max(0,int((now-datetime.fromisoformat(at)).total_seconds()))
    return dict(kind=kind,at=at,age_seconds=age,interval_seconds=INTERVALS.get(name,86400),
                next_refresh_in=next_in(name,now,day,retry=retry) if kind=='intraday' else None)
