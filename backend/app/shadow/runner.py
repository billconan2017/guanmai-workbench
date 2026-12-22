"""Gated, one-writer shadow runner. No dependency on a chat, broker, or live account."""
import asyncio
from contextlib import suppress
from datetime import datetime
import fcntl
import logging
import os
import time

from sqlalchemy.exc import SQLAlchemyError

from app.services.data_evidence import SH, quote_time
from app.services import disclosure_guard
from app.services.market_session import session_calendar, session_state, stored_calendar
from app.shadow import holdings, ledger, pilot, signals, store

LOG = logging.getLogger(__name__)
_task = None


def clock():
    return datetime.now(SH)


def session_due(at, docs):
    hm = at.strftime('%H:%M')
    if at.weekday() >= 5:
        return False
    if '09:26' <= hm <= '11:31' or '13:00' <= hm < '15:00':
        return True
    today = at.date().isoformat()
    last = docs.get('report') or {}
    return hm >= '15:00' and (not last.get('settled') or last.get('day') != today)


def public_feed(feed):
    last={}
    for e in feed.get('events',[]):
        last[e['code'],e['strategy']]={k:e.get(k) for k in ('code','strategy','quote','state','reason')}
    roster=[dict(code=k,**{field:r.get(field) for field in ('name','rank','score','formal','auction_pct','board')})
            for k,r in feed.get('roster',{}).items()]
    return dict(day=feed.get('day'),roster=sorted(roster,key=lambda r:r['rank']),
                assessments=list(last.values()),source_status=feed.get('status'),
                leadership=feed.get('leadership'))


async def preview(docs, config, at, days):
    """Pilot day leader study is observations only. Never replay these as orders."""
    feed=docs.setdefault('pilot_feed',{})
    if feed.get('finished') or config['day'] not in days or at.date().isoformat()!=config['day']:
        return False
    if at.strftime('%H:%M')>='09:47':
        feed.update(day=config['day'],finished=at.isoformat(),status='首阴观察结束' if feed.get('frozen_at') else '竞价缺证')
    else:
        await signals.collect(feed,at,days,preview_only=True)
    docs['gate']=dict(day=config['day'],status='waiting',reason='等待午间实测核对')
    docs.update(asof=at.isoformat(),preview=public_feed(feed))
    return True


def review(report, feed):
    portfolio = report['strategies']
    active = [o for o in report['orders'] if o['side']=='buy']
    selected = active[0]['code'] if active else None
    traces = feed.get('events', [])
    issues = [v for v in traces if v.get('state')=='缺证']
    for r in portfolio:
        r['gaps'] = sum(e['strategy']==r['strategy'] for e in issues)
        r['checked'] = len({e['code'] for e in traces if e.get('strategy')==r['strategy']})
    report.update(**public_feed(feed), selected=selected,
                  source_day=feed.get('day'),
                  snapshot_time=feed.get('batch_at') or feed.get('frozen_at'),
                  gaps=len(issues), watched=len(feed.get('observations',[])),
                  breadth=feed.get('breadth',{}).get('09:40'),
                  review_count=feed.get('review_count'), previous=feed.get('previous'))
    if report.get('settled'):
        report['summary'] = '已买入 '+selected if selected else (
            '持仓跨日' if report['positions'] else '今日已卖出' if report['orders'] else
            '回撤暂停' if report['pause']['active'] else '竞价或分钟证据不足' if issues or not feed.get('frozen_at')
            else '未通过资金或交易检查' if report['decisions'] else '无可执行信号')
    else:
        report['summary'] = report['status']
    return report


def promote(docs, config, at, days):
    result = pilot.verify(config,at,days)
    if result['status']=='passed':
        if docs.get('ledger'):
            raise ValueError('refusing to replace existing account')
        docs['ledger']=result.pop('ledger')
        report=result.pop('report')
        source = result.pop('snapshot')
        docs['source']=dict(day=config['day'], status='首日验收通过', frozen_at=source.get('frozen'),
                            roster=source.get('roster',{}), breadth={'09:40':result['breadth']},
                            finished=result['approved_at'])
        docs['report']=review(report, docs['source'])
    docs.update(gate=result,asof=at.isoformat())
    LOG.info('Shadow acceptance %s %s',result['status'],result['reason'])


async def _entry_blocks(feed, now, *, purchase=False):
    """One fresh private read per signal round, after asynchronous quote checks."""
    signals = [r for r in feed.get('signals',[]) if r.get('formal') is True]
    if not signals:
        return {}
    risk = await asyncio.to_thread(disclosure_guard.screening, now.date().isoformat(), now)
    from app.services import entry_preflight
    check_band = purchase and entry_preflight.enabled()
    if check_band:
        issuers = entry_preflight._read(entry_preflight.directory() / "issuer-status.json")
    blocked = {}
    for row in signals:
        hit = disclosure_guard.block_for(risk, row.get('code'), row.get('name'))
        if hit:
            blocked[row['code']] = hit
        elif check_band:
            _, issue = entry_preflight.before_buy(row['code'],row.get('name'),
                now.date().isoformat(),now,risk,issuers,signal=row)
            if issue:
                blocked[row['code']] = dict(reason=issue,source='entry_preflight',checked_at=now.isoformat())
    return blocked


async def step(docs, at, days):
    """One checkpoint. Only evaluate on actual current-day inputs."""
    day = at.date().isoformat()
    if day not in days or not session_due(at,docs):
        return False
    hm=at.strftime('%H:%M')
    closing=hm>='15:00'
    account=docs['ledger']
    if account.get('day') and day < account['day']:
        return False
    if docs['source']['day'] != day:
        docs['previous_breadth']=docs['source'].get('breadth',{}).get('09:40')
        docs['source']=dict(day=day,status='等待当日竞价',breadth={})
        docs['limits']={}
        docs['last_held']=None
    feed=docs['source']
    held=ledger.held_codes(account)
    morning=hm<='11:31' and not feed.get('finished') and day>docs['gate']['day']
    # Exits take precedence over any new purchase; slow data never create a backdated entry.
    packets={}
    issue=[]
    if held and (closing or ('09:30'<=hm<'11:30' or '13:00'<=hm<'15:00')):
        try:
            packets=await asyncio.wait_for(holdings.packets(account,docs.setdefault('limits',{}),closing),14)
        except Exception as exc:
            issue.append('持仓核价失败 '+type(exc).__name__)
    if morning:
        # collect creates its own complete frame. Never pass a partially initialized day.
        if 'tracks' not in feed:
            feed=docs['source']={}
        try:
            await signals.collect(feed,clock(),days)
        except Exception as exc:
            LOG.warning('Shadow feed %s: %s',day,type(exc).__name__)
            issue.append('候选数据待核 '+type(exc).__name__)
    if feed.get('day')!=day:
        feed=docs['source']=dict(day=day,status='当日未取到竞价',breadth={})
    if hm>='11:30' and not feed.get('frozen_at'):
        feed['status']='竞价缺证，不补单'
    now=clock()
    if now.date()!=at.date():
        return False
    permitted = [r for r in feed.get('signals',[]) if r.get('formal') is True]
    processed = {r['signal_id'] for r in account.get('decisions',[]) if r.get('at','').startswith(day)}
    blocked = {}
    if any(r.get('id') not in processed for r in permitted):
        blocked = await _entry_blocks(feed, now, purchase=True)
        # A late private read must never backdate an entry or extend its window.
        now = clock()
        if now.date() != at.date():
            return False
    updated,r=ledger.advance(account,now,days,signals=permitted,packets=packets,
                             breadth=docs.get('previous_breadth'),settle=closing,blocked=blocked)
    if closing and not r.get('settled'):
        issue.append('收盘价未核齐，保留持仓')
    docs.update(ledger=updated,report=review(r,feed),asof=now.isoformat(),issue=' · '.join(issue))
    return True


def _observe_signals(feed, at, blocked=None):
    """Same time/rank order and input validation as ledger._entries, no cash or fills."""
    checked = feed.setdefault('screened', {})
    def priority(row):
        return quote_time(row['quote']), row['rank'], row['code'], row['strategy']
    for sig in sorted(feed.get('signals', []), key=priority):
        ident = sig['id']
        if ident in checked or sig.get('day') != feed['day'] or sig.get('formal') is not True:
            continue
        warning = (blocked or {}).get(sig['code'])
        issue = '公告风险：'+warning['reason'] if warning else ledger._signal_error(sig, feed['day'], at)
        checked[ident] = issue or '验价通过'
        if not issue and not feed.get('preferred'):
            feed['preferred'] = {k:sig[k] for k in
                                 ('id','code','name','strategy','quote','received','at','rank','reason')}
            feed['preferred']['screened_at'] = at.isoformat()


def _screen_report(feed, at):
    item = public_feed(feed)
    groups = []
    for name in ledger.STRATEGIES:
        names = [k for k,v in feed['tracks'].items() if name in v]
        outcomes = [r for r in item['assessments'] if r['strategy']==name]
        groups.append(dict(strategy=name, codes=names, checked=len(outcomes),
                           triggered=sum(r['state']=='信号' for r in outcomes),
                           gaps=sum(r['state']=='缺证' for r in outcomes)))
    selected = feed.get('preferred')
    if selected:
        note = '已选出观察标的'
    elif not feed.get('frozen_at') or not feed['roster']:
        note = feed['status']
    elif feed.get('finished'):
        note = ('部分缺证，未选出' if any(g['gaps'] for g in groups)
                else '无通过验价的正式信号')
    else:
        note = '等待盘中确认'
    return dict(**item, asof=at.isoformat(), observation_only=True,
                preferred=selected, strategies=groups, summary=note,
                finished=feed.get('finished'), frozen_at=feed.get('frozen_at'),
                batch_at=feed.get('batch_at'), previous=feed.get('previous'),
                breadth=feed.get('breadth',{}).get('09:40'), validation=feed.get('screened',{}))


async def screen_day(at, days):
    """Observe later sessions when the fixed pilot is unapproved. Caller owns writer.lock."""
    day, hm = at.date().isoformat(), at.strftime('%H:%M')
    if day not in days or at.weekday() >= 5 or hm < '09:26':
        return 3 if day in days and hm == '09:25' else 30
    checkpoint = await asyncio.to_thread(store.load_screen, day)
    feed = checkpoint.get('feed') or signals._day(day)
    if feed.get('finished'):
        return 60
    if not feed.get('frozen_at') and hm >= '09:30':
        feed.update(status='未按时冻结竞价，不补选',finished=at.isoformat())
    elif hm >= '11:30':
        feed.update(status='观察窗口已结束，不补选',finished=at.isoformat())
    else:
        await signals.collect(feed,at,days,observation_only=True)
    checked = clock()
    if checked.date() != at.date() or checked < at:
        return 5
    blocked = await _entry_blocks(feed, checked)
    checked = clock()
    if checked.date() != at.date() or checked < at:
        return 5
    _observe_signals(feed, checked, blocked)
    result = _screen_report(feed, checked)
    await asyncio.to_thread(store.save_screen, feed, result)
    if feed.get('finished'):
        LOG.info('Shadow observation %s: %s', day, result['summary'])
    return 60 if feed.get('finished') else 5


async def _screen_calendar(at, cached):
    """A failed refresh cannot open a holiday or erase an already verified session."""
    day = at.date().isoformat()
    try:
        days = sorted(set(await asyncio.wait_for(stored_calendar(), 3) or []))
    except (TimeoutError, OSError, SQLAlchemyError):
        days = []
    if session_state(day, days)['state'] != 'unknown':
        return days
    # Only reuse a list checked today. On restart read an actual same-day
    # calendar receipt, never an earlier year's schedule or a weekday guess.
    if day in cached:
        return cached
    if '09:25' <= at.strftime('%H:%M') < '11:30':
        try:
            receipt = await asyncio.wait_for(session_calendar(None, at), 2)
        except (TimeoutError, OSError, SQLAlchemyError):
            receipt = []
        if receipt:
            years = {d[:4] for d in receipt}
            days = sorted(set(receipt).union(d for d in days if d[:4] not in years))
    return days


async def run(config):
    # A second process cannot run another account on the same files.
    with (store.root()/'writer.lock').open('a') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        days=[]
        refresh=0.
        calendar_day=None
        calendar_unknown=True
        rev, docs=await asyncio.to_thread(store.load)
        if docs and docs['gate']['day']!=config['day']:
            raise ValueError('不同试验批次不可覆盖已有资金')
        while True:
            at=clock()
            day=at.date().isoformat()
            hm=at.strftime('%H:%M')
            delay=30
            try:
                precheck=not docs.get('ledger') and (day,hm)<(config['day'],'11:32')
                if precheck and not (day==config['day'] and '09:26'<=hm<'09:48'):
                    await asyncio.sleep(10)
                    continue
                observing = not docs.get('ledger') and day > config['day']
                if observing and (day != calendar_day or time.monotonic() >= refresh):
                    days=await _screen_calendar(at, days if calendar_day == day else [])
                    calendar_day=day
                    calendar_unknown=session_state(day, days)['state']=='unknown'
                    retry=5 if '09:25' <= hm < '11:30' else 60
                    refresh=time.monotonic()+(retry if calendar_unknown else 600)
                    at=clock()
                    if at.date().isoformat()!=day:
                        continue
                elif not observing and time.monotonic()>=refresh:
                    days=sorted(set(await stored_calendar()))
                    refresh=time.monotonic()+(600 if day in days else 60)
                changed=False
                if precheck:
                    changed=await preview(docs,config,at,days)
                    delay=4 if changed else 15
                elif observing:
                    # Expired evidence must never activate an account on a later day.
                    if calendar_unknown and '09:25' <= at.strftime('%H:%M') < '11:30':
                        delay=5
                    else:
                        delay=await screen_day(at,days)
                elif not docs.get('ledger'):
                    await asyncio.to_thread(promote,docs,config,at,days)
                    changed=True
                    delay=2 if docs.get('ledger') else (60 if day==config['day'] else 900)
                elif day in days and session_due(at,docs):
                    held=ledger.held_codes(docs['ledger'])
                    active=not docs['source'].get('finished') and hm<='11:31'
                    changed=await step(docs,at,days)
                    delay=(5 if active else 15 if held else 30) if hm<'15:00' else (60 if hm<'15:40' else 900)
                elif hm in ('09:25','12:59') and day in days:
                    delay=3
                if changed:
                    rev=await asyncio.to_thread(store.save,rev,docs)
            except Exception as exc:
                LOG.error('Shadow checkpoint failed (%s), keeping last committed state',type(exc).__name__)
                rev,docs=await asyncio.to_thread(store.load)
                delay=12
            await asyncio.sleep(delay)


def start():
    global _task
    if os.environ.get('FUPAN_TEST_DB')=='1' or _task and not _task.done():
        return
    try:
        config=store.configuration()
        if config.get('enabled') is True:
            _task=asyncio.create_task(run(config),name='guanmai-shadow')
    except (OSError,ValueError):
        LOG.error('Shadow configuration unreadable; account stays disabled')


async def stop():
    global _task
    if _task:
        _task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await _task
        _task=None


def running():
    return bool(_task and not _task.done())
