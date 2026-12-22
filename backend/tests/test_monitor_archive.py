"""Native radar dates, subscription-free HTTP reads and bounded late recovery."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta

import pytest

from app.chart_feed.market_snapshots import MarketSnapshots, SnapshotStore
from app.chart_feed.monitor_archive import recovery_target
from app.services.data_evidence import SH
from app.services.market_panels import MONITOR_APIS, qualified_source

DAY = '2026-12-11'
PANEL = 'intraday-monitor'
CALENDAR = ['2026-12-10', DAY, '2026-12-14', '2026-12-15']


def at(day=DAY, hm='15:35'):
    return datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SH)


def row(**overrides):
    return dict(dict(t=DAY, dm='sh603778', mc='样本', c=3.67, h=4, l=3.66, zdf=-10.05,
                     v=15843800, pv=656700, zjf=2312.64, szday=3, flday=4), **overrides)


class Source:
    def __init__(self, root, now):
        self.now = now
        self.calls = Counter()
        self.omit = set()
        self.stamp = None
        self.day = DAY
        self.service = MarketSnapshots(SnapshotStore(root),request=self.request,evidence=self.empty,
                                       session=self.session,clock=lambda:self.now)

    async def request(self,api,params):
        assert api in MONITOR_APIS and params == {}
        self.calls[api] += 1
        await asyncio.sleep(.001)
        if api in self.omit:
            return dict(ok=False,code='timeout')
        return dict(ok=True,data=[row(t=self.day)],_meta={'fetchedAt':(self.stamp or self.now).isoformat()})

    async def empty(self,day,apis):
        return {}

    async def session(self,day):
        return {'state':'open' if day in CALENDAR else 'closed'}


def test_only_recover_last_confirmed_session_in_morning_window():
    for d in ('2026-12-12','2026-12-13','2026-12-14'):
        assert recovery_target(at(d,'08:35'),CALENDAR) == DAY
    assert recovery_target(at('2026-12-14','08:35'),[DAY,'2026-12-15']) == DAY  # holiday
    assert recovery_target(at('2026-12-14','09:00'),CALENDAR) is None
    assert recovery_target(at('2026-12-14','08:35'),[]) is None
    assert recovery_target(at('2026-12-14','08:35'),[DAY]) is None


def test_source_never_accepts_mixed_dates_conflicting_duplicates_or_missing_required_fields():
    def checked(*rows,api='monitor_new_high'):
        return qualified_source(api,list(rows),DAY,at())
    assert not checked(row(),row(t='2026-12-10'))
    assert not checked(row(),row(c=3.68))
    assert checked(row(),row()) == [row()]
    assert not checked(row(c=None))
    assert not checked(row(pv=0),api='monitor_turnover_surge')
    assert not checked(row(szday=2.5),api='monitor_rise_days')
    assert not checked(row(flday=None),api='monitor_volume_surge_days')


async def test_late_receipts_keep_date_and_real_arrival_singleflight_then_idempotent(tmp_path):
    w=Source(tmp_path,at('2026-12-12','08:35'))
    service=w.service
    await asyncio.gather(*(service.recover_monitor(CALENDAR) for _ in range(8)))
    assert w.calls == Counter(MONITOR_APIS)
    base=service.store.path(PANEL,DAY)
    assert base.samefile(base.with_stem(PANEL+'_eod'))
    before=base.stat().st_mtime_ns
    panel=await service.get(PANEL,DAY)
    assert panel['status']=='ready' and panel['radar']['late'] and not panel['gaps']
    assert panel['radar']['business_day']==DAY
    assert panel['updated_at']==w.now.isoformat()
    assert all(s['received_at']==w.now.isoformat() and s['late'] for s in panel['radar']['receipts'].values())
    surge=panel['turnover_surge'][0]
    assert round(surge['volume_ratio'],2)==24.13
    assert round(surge['volume_change_pct'],2)==2312.64
    assert (await service.get(PANEL,'2026-12-12'))['status']=='missing'
    w.now=at('2026-12-14','08:35')
    await service.recover_monitor(CALENDAR)
    assert w.calls==Counter(MONITOR_APIS) and before==base.stat().st_mtime_ns
    with pytest.raises(FileExistsError):
        service.store.write(PANEL,DAY,service.store.read(PANEL,DAY),kind='eod',create_only=True)


async def test_stale_intraday_source_and_future_receipts_do_not_leak_into_today(tmp_path):
    w=Source(tmp_path,at(DAY,'10:11'))
    w.day='2026-12-10'
    result=await w.service.collect(PANEL,DAY,intraday=True)
    assert result['status']=='missing' and '2026-12-10' in result['source_errors'][MONITOR_APIS[0]]
    assert w.service.store.read(PANEL,DAY) is None
    w.day=DAY
    w.now=at()
    w.stamp=w.now+timedelta(minutes=2)
    result=await w.service.collect(PANEL,DAY,daily=True)
    assert result['status']=='missing'
    assert not w.service.store.path(PANEL,DAY).exists()


async def test_close_partial_retries_only_the_gap_without_changing_other_receipts(tmp_path):
    w=Source(tmp_path,at())
    api=MONITOR_APIS[0]
    w.omit={api}
    await w.service.collect(PANEL,DAY,daily=True)
    old=await w.service.get(PANEL,DAY)
    assert old['status']=='partial' and old['gaps'] and not old['radar']['late']
    w.now=at('2026-12-12','08:35')
    w.omit.clear()
    w.day='2026-12-10'
    path=w.service.store.path(PANEL,DAY)
    before=path.stat().st_mtime_ns
    await w.service.recover_monitor(CALENDAR)
    assert before==path.stat().st_mtime_ns
    w.day=DAY
    w.now=at('2026-12-13','08:35')
    await w.service.recover_monitor(CALENDAR)
    result=await w.service.get(PANEL,DAY)
    assert w.calls==Counter(MONITOR_APIS)+Counter({api:2})
    assert result['status']=='ready'
    assert result['radar']['receipts'][api]['received_at']==w.now.isoformat()
    for other,receipt in old['radar']['receipts'].items():
        assert result['radar']['receipts'][other]==receipt


async def test_intraday_file_is_not_a_verified_close(tmp_path):
    w=Source(tmp_path,at(DAY,'10:11'))
    await w.service.collect(PANEL,DAY,intraday=True)
    w.now=at('2026-12-12','08:35')
    panel=await w.service.get(PANEL,DAY)
    assert panel['status']=='partial' and panel['snapshot_scope']=='last_available'
    await w.service.recover_monitor(CALENDAR)
    verified=await w.service.get(PANEL,DAY)
    assert verified['status']=='ready' and verified['source_window']['kind']=='eod'
    assert verified['radar']['late']
    assert (tmp_path/DAY/'intraday'/'1011'/(PANEL+'.parquet')).exists()
