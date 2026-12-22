"""Read-only verification of daily inputs, distinct from scheduler exit codes."""
from datetime import datetime
import json
from pathlib import Path

from sqlalchemy import text

from app.database import engine
from app.liangmai.parsing import number, snapshot_records, records
from app.services.data_quality_gate import MINUTE, slots, instant
from app.services.data_evidence import SH, quote_time
from app.services.paper_account import fresh
from app.services.market_session import session_state, stored_calendar
from app.services.order_ledger import selfcheck
from app.services.paper_periods import for_day

HEALTH = Path.home()/'.local/share/guanmai/health'


def job_day(job, now, days):
    day = now.date().isoformat()
    state = session_state(day, days)
    if state['state'] == 'unknown':
        raise RuntimeError('交易日历范围未核实')
    # A persistent history timer may fire after midnight. Never create a
    # real-time or auction receipt for a day that has already ended.
    if job == 'history-backfill' and now.strftime('%H:%M') < '08:00':
        return max((d for d in days if d < day), default=None)
    if not state['is_trade_day']:
        return None
    if job != 'preopen-check' and now.strftime('%H:%M') < '15:35':
        return None
    return day


def is_live_check(hm):
    return '09:35' <= hm < '11:30' or '13:05' <= hm < '15:00'


def recent_codes(rows, now, roster=None):
    return len({row['code'] for row in rows if row.get('code')
                and (roster is None or row['code'] in roster)
                and number(row.get('pc')) is not None and fresh(row, now)})


def coverage_summary(now, counts):
    # A minute is graded only after both its close and a 120s arrival grace.
    # The second counter uses immutable first arrivals, not a later minute upsert.
    closed = [m for m in slots(now.date()) if m + 3*MINUTE <= now]
    missing = [m.strftime('%H:%M') for m in closed if counts.get(m,(0,0))[0] < 5000]
    wide = len(closed) - len(missing)
    return dict(through=closed[-1].strftime('%H:%M') if closed else None, minutes=len(closed),
                minutes_5000=wide, under_5000=missing,
                by_minute_end=sum(counts.get(m,(0,0))[1]>=5000 for m in closed),
                pct=round(wide*100/len(closed),2) if closed else None)


async def market_receipts(conn, now):
    """Independent source clock and receipt clock. Only run from the local timer."""
    from app.services.workbench import code_of
    day = now.date()
    master = await conn.scalar(text("""SELECT payload FROM wb_evidence_history
        WHERE api='basic_stock_list' AND trade_date=:day AND status IN ('ready','local')
        AND fetched_at<=:cutoff ORDER BY fetched_at DESC, id DESC LIMIT 1"""),
        dict(day=day.isoformat(),cutoff=min(now,instant(day,15))))
    roster = {code_of(row) for row in records(master)} - {None}
    if not roster:
        return None, None
    # Require both actual transport receipt and the recorded evidence clock.
    # A later update of the minute row must not erase an earlier qualifying packet.
    # Same-day data is hot in PG. Match the dated roster. Never include synthetic
    # carries, native candidate bars, partial receipts with no accepted tape, or ETFs.
    rows = await conn.execute(text("""
        WITH symbols AS (SELECT unnest(CAST(:codes AS varchar[])) AS code),
        arrived AS (
            SELECT o.minute, o.code, min(greatest(r.observed_at,h.fetched_at)) AS first_arrival
            FROM wb_feed_receipt r JOIN wb_feed_observation o USING(evidence_id)
            JOIN wb_evidence_history h ON h.id=r.evidence_id
            JOIN symbols USING(code)
            WHERE h.status='ready' AND h.fetched_at<=:now AND r.trade_date=:day AND r.quality='ok' AND o.quality='ok'
              AND o.source_at<=r.observed_at AND r.observed_at<=:now
              AND greatest(r.observed_at,h.fetched_at)<=o.source_at + interval '120 seconds'
              AND date_trunc('minute',o.source_at)=o.minute
            GROUP BY o.minute,o.code
        ), early AS (
            SELECT minute,count(*) FILTER (WHERE first_arrival < minute + interval '1 minute') AS n,
                   count(*) AS within_120 FROM arrived GROUP BY minute
        ), stored AS (
            SELECT minute,count(*) AS n FROM wb_market_minute m JOIN symbols USING(code)
            WHERE trade_date=:day AND quality='ok' AND source_at<=observed_at
              AND observed_at<=:now AND date_trunc('minute',source_at)=minute
            GROUP BY minute
        )
        SELECT minute,coalesce(s.n,0),coalesce(e.n,0),coalesce(e.within_120,0)
        FROM stored s FULL OUTER JOIN early e USING(minute)
        """), dict(day=day,codes=sorted(roster),now=now))
    source_minutes = {m.astimezone(SH):(n,early,strict) for m,n,early,strict in rows}
    result = coverage_summary(now,source_minutes)
    checked = [source_minutes.get(m,(0,0,0)) for m in slots(day) if m + 3*MINUTE <= now]
    result.update(roster=len(roster), source_120s=sum(n>=5000 for _,_,n in checked),
                  warehouse_points=sum(n for n,_,_ in checked),
                  verified_points=sum(n for _,_,n in checked))
    return roster, result


def preopen(day, previous):
    try:
        receipt = json.loads((HEALTH/'preopen.json').read_bytes())
    except (ValueError, OSError):
        return 'missing'
    if receipt.get('day') != day or receipt.get('previous') != previous:
        return 'outdated'
    return 'ready' if receipt.get('ok') is True else 'failed'


def panel_receipts(day, now, root):
    # The upstream timestamp of the data can be much older than the time a
    # scheduled request finished. Always check the stored source timestamp.
    from app.chart_feed import panel_windows
    latest = panel_windows.read_latest(root, day)
    result = {}
    for name, seconds in panel_windows.INTERVALS.items():
        entry = latest.get(name) or {}
        at = quote_time(entry.get('at'))
        slot = str(entry.get('slot') or '')
        status = 'missing'
        age = None
        if (len(slot)==4 and slot.isdigit() and at and at.date()==now.date() and
                (root/day/'intraday'/slot/(name+'.parquet')).is_file()):
            age = (now-at).total_seconds()
            status = entry.get('status') or 'missing'
            if not 0 <= age <= 2*seconds:
                status = 'stale'
        result[name] = dict(at=entry.get('at'), age_seconds=age, status=status)
    return result


def latest():
    path=HEALTH/'session-watch.json'
    try:
        data=json.loads(path.read_bytes())
    except (OSError,ValueError):
        return dict(status='missing',reason='尚无换日检查记录')
    data['checked_today']=data.get('day')==datetime.now(SH).date().isoformat()
    return data


async def inspect(now):
    day=now.date().isoformat()
    hm=now.strftime('%H:%M')
    days=await stored_calendar()
    calendar=session_state(day,days)
    previous=max((d for d in days if d<day),default=None)
    result=dict(day=day,at=now.isoformat(),calendar=calendar['state'],previous=previous,
                next=calendar['next_trade_date'],issues=[],status='ready')
    issues=result['issues']
    if calendar['state']=='unknown' or not previous:
        result.update(status='unknown',issues=['交易日历不完整'])
        return result
    async with engine.begin() as c:
        await c.execute(text('SET TRANSACTION READ ONLY'))
        batch=(await c.execute(text("""SELECT created_at,jsonb_array_length(payload->'rows') AS n
            FROM wb_paper_batches WHERE trade_date=:p AND phase='review'"""),dict(p=previous))).first()
        result['previous_candidates']=batch.n if batch else None
        if not batch or batch.n is None or batch.created_at.astimezone(SH).date().isoformat()!=previous:
            issues.append('上个交易日观察池未按时冻结')
        state=await c.scalar(text('SELECT state FROM wb_sim_account WHERE id=1'))
        if not state:
            issues.append('未找到模拟账户')
        else:
            v=for_day(state,day)[0]
            check=selfcheck(v)
            result['paper']=dict(open_positions=check['open_positions'],balanced=check['passed'],
                                 initial=v['rules']['initial_cash'],last_tick=v.get('last_tick'))
            if not check['passed'] or len([x for x in v['positions'] if not x.get('closed_at')])>v['rules']['max_positions']:
                issues.append('模拟记账或持股数量异常')
        if not calendar['is_trade_day'] or hm < '15:00' or hm >= '18:00':
            from app.services.experimental_factor import snapshot
            as_of = day if calendar['is_trade_day'] and hm >= '18:00' else previous
            factor = snapshot(as_of)
            result['research'] = dict(day=as_of, status=factor['status'],
                available_at=factor.get('available_at'), count=len(factor.get('items',{})),
                missing=len(factor.get('missing',{})))
            if factor.get('kind')!='research' or not factor.get('items'):
                issues.append(as_of+' 盘后模型结果缺失')
        if not calendar['is_trade_day']:
            result['status']='warning' if issues else 'closed'
            return result
        args={'d':day}
        if hm >= '09:10':
            result['preopen'] = preopen(day,previous)
            if result['preopen'] != 'ready':
                issues.append('本交易日盘前自检未通过或未收到')
        if hm>='09:27':
            a=(await c.execute(text("""SELECT count(*),max(received_count),max(source_fresh_count),
                max(fields_valid_total),count(*) FILTER (WHERE received_count>0 AND source_fresh_count>0 AND fields_valid_total>0) FROM wb_auction_poll_rounds WHERE trade_date=:d"""),args)).one()
            result['auction']=dict(rounds=a[0],best_received=a[1],best_fresh=a[2],best_fields=a[3],effective_rounds=a[4])
            if not a[4]:issues.append('竞价无有效实收')
        if hm>='09:33':
            pre=await c.scalar(text("SELECT payload->>'previous_date' FROM wb_paper_batches WHERE trade_date=:d AND phase='pre'"),args)
            result['pre_source_day']=pre
            if pre!=previous:issues.append('竞价池与上一交易日未衔接')
            count=await c.scalar(text("SELECT count(*) FROM wb_paper_signals WHERE trade_date=:d AND strategy='morning_dynamic_v2'"),args)
            result['registered']=count
            if batch and batch.n and not count:issues.append('当日动态候选尚未登记')
            audit=await c.scalar(text('SELECT max(created_at) FROM wb_sim_audit WHERE day=:d'),args)
            result['audit_at']=audit.astimezone(SH).isoformat() if audit else None
            if not audit or (is_live_check(hm) and not 0 <= (now-audit).total_seconds() <= 240):
                issues.append('模拟执行记录缺失或滞后')
        if hm >= '09:35':
            roster, coverage = await market_receipts(c,now)
            result['coverage'] = coverage
            if coverage is None:
                issues.append('缺少当日全市场名册，无法核验覆盖')
            elif coverage['minutes_5000']*100 < 95*coverage['minutes']:
                issues.append('已核分钟中，全市场达到5000只的比例低于95%')
            if coverage and coverage['minutes_5000'] != coverage['source_120s']:
                issues.append('入仓与两分钟内原始实收的达标分钟数不同')
        if is_live_check(hm):
            payload=await c.scalar(text("SELECT payload FROM wb_evidence WHERE api='market_snapshot_all' AND trade_date=:d"),args)
            result['fresh_codes']=recent_codes(snapshot_records(payload),now,roster or set())
            if result['fresh_codes']<4500:issues.append('两分钟内有效报价不足4500只')
            for api in ['stockpool_limit_up','stockpool_broken_board']:
                ts=await c.scalar(text("""SELECT fetched_at FROM wb_evidence
                    WHERE trade_date=:d AND api=:api AND status IN ('ready','local')"""),dict(d=day,api=api))
                result[api]=ts.astimezone(SH).isoformat() if ts else None
                if not ts or not 0<=(now-ts).total_seconds()<=600:
                    issues.append(api+' 近十分钟未核实')
            from app.chart_feed.market_snapshots import archive_store
            result['panels'] = panel_receipts(day,now,archive_store.root)
            for name,label in [('mood-snapshot','情绪'),('capital-flow','资金'),('intraday-monitor','雷达')]:
                status = result['panels'][name]['status']
                if status not in ('ready','partial'):
                    issues.append(label+('源行情滞后' if status=='stale' else '未收到当日盘中截面'))
        if hm>='18:00':
            batch=await c.scalar(text("""SELECT created_at FROM wb_paper_batches
                WHERE trade_date=:d AND phase='review'"""),args)
            if not batch or batch.astimezone(SH).date().isoformat()!=day:
                issues.append('当日收盘观察池未冻结')
            from app.chart_feed.market_snapshots import archive_store
            result['archives'] = {}
            names=['auction-review','capital-flow','mood-snapshot','intraday-monitor']
            if hm>='19:30':names.append('lhb-daily')
            for name in names:
                base = archive_store.path(name,day)
                path = base.with_stem(name+'_eod')
                record = archive_store._read_path(path if path.is_file() else base,name,day)
                status = 'missing'
                if record and record.sources:
                    checked = datetime.fromisoformat(record.checked_at).astimezone(SH)
                    if checked.date().isoformat()==day and '15:35'<=checked.strftime('%H:%M') and checked<=now:
                        status=record.body.get('status','missing')
                result['archives'][name]=status
                if status!='ready':
                    issues.append(name+(' 收盘分区有缺项' if status=='partial' else ' 收盘分区未核实'))
    result['status']='warning' if issues else 'ready'
    return result
