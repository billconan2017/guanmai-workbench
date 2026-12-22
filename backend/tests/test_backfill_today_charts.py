"""Local, synthetic tests: no gateway, database or production chart store."""
from datetime import datetime
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts import backfill_today_charts as job

DAY = '2026-12-14'
CODE = '600198'


def at(t):
    return datetime.fromisoformat(DAY+'T'+t).replace(tzinfo=job.SH)


def wire(code, t):
    return dict(code=code,t=t.isoformat(),o=10,h=11,l=9,c=10,v=1,a=1000)


def test_calendar_scope_and_complete_cutoff():
    end = job.goal(DAY,'15:00',at('10:30'),[DAY])
    for day,hh,calendar in [(DAY,'15:00',[]),(DAY,'12:30',[DAY]),('2026-12-11','15:00',['2026-12-11'])]:
        with pytest.raises(ValueError):
            job.goal(day,hh,at('10:00'),calendar)
    assert not list(job.windows(end,at('09:31:04'),set()))
    assert [len(w) for w in job.windows(end,at('10:30:05'),set())]==[60]
    assert [len(w) for w in job.windows(end,at('12:30'),set())]==[60,60]
    windows = list(job.windows(end,at('13:22:01'),set()))
    assert windows[0][-1]==at('13:21') and windows[0][0]==at('13:01')
    assert [len(w) for w in job.windows(end,at('15:01'),set())]==[60]*4
    with pytest.raises(ValueError):
        job.Pace(51)
    # Post-close archive passes may double the cadence; the standard lane
    # (120/min) and global budget (180/min) still bound the wire.
    assert job.Pace(100,[DAY]).spacing == 74/100
    with pytest.raises(ValueError):
        job.Pace(101,[DAY])
    with pytest.raises(ValueError):
        job.Pace(51,None)


class NoDelay:
    async def wait(self):
        pass

    def pause(self,seconds):
        self.backoff = seconds


async def test_sparse_calibration_one_wire_and_idempotent(tmp_path,monkeypatch):
    store = job.ParquetStore(tmp_path)
    received = at('10:31')
    monkeypatch.setattr(job,'now',lambda:received)
    calls=[]
    async def request(code,slots,active,**kw):
        assert not active and job.history_lane.get()=='historical'
        calls.append(slots)
        data=[wire(code,t) for t in slots]+[wire('000001',at('09:32')),wire(code,at('10:31'))]
        return dict(ok=True,data=data)
    monkeypatch.setattr(job.watch_minutes,'request',request)
    times = job.cal.due_minutes(at('10:30'))
    source = [dict(t=t.isoformat(),source_at=t.isoformat(),observed_at=received.isoformat(),
                   quality='calibrated',source='kline_vip_history',o=10,h=11,l=9,c=10) for t in times[::2]]
    result = await job.one(store,CODE,at('10:30'),NoDelay(),source)
    assert len(calls)==1 and len(calls[0])==59 and not result['missing']
    native = store.intraday_frames(CODE,DAY,now=received)['1m']
    assert native.quality['observed_at']==received.isoformat()
    again = await job.one(store,CODE,at('10:30'),NoDelay(),source)
    assert not again['attempts'] and not again['missing'] and again['calibrated_only']==1


async def test_retry_gaps_and_resume(tmp_path,monkeypatch):
    store=job.ParquetStore(tmp_path)
    monkeypatch.setattr(job,'now',lambda:at('10:31'))
    async def calibration(*args):
        return {}
    monkeypatch.setattr(job.cal,'read_minutes',calibration)
    calls=[]
    async def request(code,slots,active,**kw):
        assert code==CODE
        calls.append(slots)
        if len(calls)==1:
            return dict(ok=False,code=429,_meta={'retryAfterSeconds':18})
        return dict(ok=True,data=[wire(code,t) for t in slots if t!=at('09:35')])
    monkeypatch.setattr(job.watch_minutes,'request',request)
    waits=[]
    async def fake_sleep(s):
        waits.append(s)
    monkeypatch.setattr(job.asyncio,'sleep',fake_sleep)
    pace=NoDelay()
    folder=tmp_path/'audit'
    await job.run(store,at('09:40'),[CODE,'920002'],pace,folder)
    assert waits==[30,120] and pace.backoff==18
    assert len(calls)==3 and calls[-1]==[at('09:35')]
    gaps=json.loads((folder/'gaps.json').read_bytes())
    assert gaps['unsupported']==['920002'] and gaps['missing']=={CODE:['09:35']}
    async def resume(code,slots,active,**kw):
        assert slots==[at('09:35')]
        return dict(ok=True,data=[wire(code,slots[0])])
    monkeypatch.setattr(job.watch_minutes,'request',resume)
    await job.run(store,at('09:40'),[CODE],pace,folder)
    checkpoint=json.loads((folder/'checkpoint.json').read_bytes())
    assert checkpoint['complete']==1 and checkpoint['added']==1


async def test_full_day_yields_until_closing_minute(tmp_path,monkeypatch):
    clock = [at('12:07')]
    store = job.ParquetStore(tmp_path)
    monkeypatch.setattr(job,'now',lambda:clock[0])
    async def calibration(*args):
        return {}
    monkeypatch.setattr(job.cal,'read_minutes',calibration)
    calls=[]
    async def request(code,slots,active,**kw):
        assert not active
        assert slots[-1]<=clock[0]-job.timedelta(seconds=5)
        assert len(slots)==60
        calls.append(slots[-1])
        return dict(ok=True,data=[wire(code,t) for t in slots],_meta={'remoteCalls':1})
    monkeypatch.setattr(job.watch_minutes,'request',request)
    async def sleep(seconds):
        clock[0] += job.timedelta(seconds=seconds)
    monkeypatch.setattr(job.asyncio,'sleep',sleep)
    await job.run(store,at('15:00'),[CODE],NoDelay(),tmp_path/'audit')
    assert sorted(calls)==[at(t) for t in ('10:30','11:30','14:00','15:00')]
    result = json.loads((tmp_path/'audit/checkpoint.json').read_bytes())
    assert result['confirmed_remote_calls']==4 and result['disk_native_minutes']==240
    assert result['disk_complete']==1 and result['missing_minutes']==0


async def test_missing_only_keeps_concurrent_update(tmp_path,monkeypatch):
    store=job.ParquetStore(tmp_path)
    received=at('10:31')
    monkeypatch.setattr(job,'now',lambda:received)
    async def request(code,slots,active,**kw):
        newer=dict(wire(code,slots[0]),c=11)
        batch=job.watch_minutes.decode(code,DAY,slots,dict(data=[newer]),received)
        store.upsert(batch)
        return dict(ok=True,data=[wire(code,t) for t in slots])
    monkeypatch.setattr(job.watch_minutes,'request',request)
    row=await job.one(store,CODE,at('09:34'),NoDelay(),[])
    assert row['added']==3 and row['native']==4
    assert store.read_frequency(CODE,DAY,'1m')[0]['close']==11


async def test_only_codes_must_belong_to_exact_roster(tmp_path,monkeypatch):
    store=job.ParquetStore(tmp_path)
    async def today(day):
        return day,{CODE}
    monkeypatch.setattr(job,'dated_directory',today)
    assert await job.scope(store,DAY,[CODE,CODE],True)==[CODE]
    with pytest.raises(ValueError):
        await job.scope(store,DAY,['300000'],True)
    async def past(day):
        return '2026-12-11',{CODE}
    monkeypatch.setattr(job,'dated_directory',past)
    with pytest.raises(ValueError):
        await job.scope(store,DAY,[CODE],True)


def test_archive_yields_market_window_and_shares_budget(tmp_path):
    calendar=[DAY,'2026-12-15']
    assert job.archive_pause(at('09:20'),calendar) > 0
    assert job.archive_pause(at('13:01'),[]) > 0
    assert job.archive_pause(at('15:35'),calendar)==0
    assert job.archive_pause(at('10:00').replace(day=13),calendar)==0
    pace1=job.Pace(50,calendar,tmp_path/'backfill.lock')
    pace2=job.Pace(50,None,tmp_path/'backfill.lock')
    assert pace1.reserve()==0 and pace2.reserve()>0


@pytest.mark.parametrize('flag',[['--codes',CODE],['--only-codes'],['--through','15:00']])
async def test_archive_rejects_scope_overrides(flag,monkeypatch):
    async def no_gateway():
        pass
    monkeypatch.setattr(job.liangmai,'close',no_gateway)
    monkeypatch.setattr(job.engine.__class__,'dispose',lambda self:no_gateway())
    args=job.parse_args(['--day',DAY,'--resume-archive',*flag])
    with pytest.raises(ValueError,match='禁止改范围'):
        await job.cli(args)


async def test_archive_requires_original_dated_full_scope(tmp_path,monkeypatch):
    folder=tmp_path/DAY
    folder.mkdir()
    old=dict(day=DAY,through='15:00',codes=[CODE,'920002'],skipped=['920002'])
    job.save(folder/'scope.json',old)
    job.save(folder/'checkpoint.json',dict(day=DAY,through='15:00'))
    (folder/'receipts.jsonl').write_text(json.dumps(dict(code=CODE,checked_at=at('10:30').isoformat()))+'\n')
    async def roster(day):
        return DAY,{CODE,'920002'}
    monkeypatch.setattr(job,'dated_directory',roster)
    for d,clock in [(DAY,at('10:30')),('2026-12-11',at('16:00'))]:
        with pytest.raises(ValueError):
            await job.archive_plan(folder,d,clock,[DAY])
    for override in [dict(day='2026-12-11'),dict(codes=[CODE]),dict(through='10:30'),dict(skipped=[])]:
        job.save(folder/'scope.json',{**old,**override})
        with pytest.raises(ValueError):
            await job.archive_plan(folder,DAY,at('16:00'),[DAY])
    job.save(folder/'scope.json',old)
    codes,prev=await job.archive_plan(folder,DAY,at('16:00'),[DAY])
    assert codes==old['codes'] and CODE in prev


async def test_archive_cross_day_verifies_disk_against_receipts_and_original_date(tmp_path,monkeypatch):
    store=job.ParquetStore(tmp_path/'bars')
    next_day = at('02:07').replace(day=15)
    monkeypatch.setattr(job,'now',lambda:next_day)
    folder=tmp_path/DAY
    folder.mkdir()
    other='000001'
    async def roster(day):
        return DAY,{CODE,other}
    monkeypatch.setattr(job,'dated_directory',roster)
    original=dict(day=DAY,through='15:00',codes=[CODE,other],skipped=[])
    job.save(folder/'scope.json',original)
    job.save(folder/'checkpoint.json',dict(day=DAY,through='15:00'))
    # The old receipt reports complete, but one actual bar was lost. Another
    # partition has the full 240 even though its receipt is absent.
    receipt=dict(code=CODE,checked_at=at('16:30').isoformat(),native=240)
    (folder/'receipts.jsonl').write_text(json.dumps(receipt)+'\n')
    slots=job.cal.due_minutes(at('15:00'))
    for code in [CODE,other]:
        rows=[wire(code,t) for t in slots if code!=CODE or t!=at('14:17')]
        store.upsert(job.watch_minutes.decode(code,DAY,slots,dict(data=rows),at('16:30')))
    calls=[]
    async def request(code,win,active,**kw):
        assert code==CODE and win==[at('14:17')] and not active
        calls.append(win)
        return dict(ok=True,data=[wire(code,win[0]),wire(code,next_day.replace(hour=10))])
    monkeypatch.setattr(job.watch_minutes,'request',request)
    async def no_pg(*args):
        pytest.fail('archive may not count live-only calibrations as native')
    monkeypatch.setattr(job.cal,'read_minutes',no_pg)
    for _ in range(2):
        codes,previous=await job.archive_plan(folder,DAY,next_day,[DAY])
        await job.run(store,at('15:00'),codes,NoDelay(),folder,previous=previous,workers=4)
    assert len(calls)==1
    assert not (store.root/'date=2026-12-15').exists()
    assert json.loads((folder/'scope.json').read_bytes())==original
    assert json.loads((folder/'checkpoint.json').read_bytes())['local_verified']==2
    assert len((folder/'archive-receipts.jsonl').read_text().splitlines())==1
    batch=store.intraday_frames(CODE,DAY,now=next_day)['1m']
    assert len(batch.rows)==240 and batch.quality['observed_at']==next_day.isoformat()


async def test_archive_no_data_retry_is_bounded_across_restarts(tmp_path,monkeypatch):
    store=job.ParquetStore(tmp_path/'bars')
    folder=tmp_path/DAY
    folder.mkdir()
    clock=at('18:15')
    monkeypatch.setattr(job,'now',lambda:clock)
    calls=[]
    async def empty_reply(code,win,active,**kw):
        calls.append(win)
        return dict(ok=True,data=[])
    async def no_wait(seconds):
        pass
    monkeypatch.setattr(job.watch_minutes,'request',empty_reply)
    monkeypatch.setattr(job.asyncio,'sleep',no_wait)
    async def no_suspension(day, codes):
        return set()
    monkeypatch.setattr(job,'suspended',no_suspension)
    await job.run(store,at('15:00'),[CODE],NoDelay(),folder,previous={})
    prior_log=folder/'archive-receipts.jsonl'
    original=prior_log.read_bytes()
    prior=json.loads(original.splitlines()[-1])
    assert len(calls)==3 and prior['retry_after']  # 整日单发 + 两轮重试
    prior_log.write_bytes(original+b'{"code":')
    await job.run(store,at('15:00'),[CODE],NoDelay(),folder,previous={CODE:prior})
    assert prior_log.read_bytes()==original and len(calls)==3
    checkpoint=json.loads((folder/'checkpoint.json').read_bytes())
    assert checkpoint['incomplete']==checkpoint['deferred']==1 and checkpoint['complete']==0


@pytest.mark.parametrize(('code','prefix','market'), [(CODE,'sh','沪深股票'),('920212','bj','北交所股票')])
def test_close_zip_is_missing_only_and_is_not_backdated(tmp_path,monkeypatch,code,prefix,market):
    from zipfile import ZipFile
    from scripts.import_minute_warehouse import _source_stamp
    monkeypatch.setenv('GUANMAI_MINUTE_ZIP_ROOT',str(tmp_path/'zip'))
    monkeypatch.setattr(job,'now',lambda:at('18:15'))
    store=job.ParquetStore(tmp_path/'bars')
    slots=job.cal.due_minutes(at('09:32'))
    due=set(slots)
    store.upsert(job.watch_minutes.decode(code,DAY,slots,{'data':[wire(code,slots[0])]},at('09:40')))
    assert job.fill_dated_zip(store,code,DAY,due)==(0,1,'zip_missing')
    folder=tmp_path/'zip'/market/'每日更新'/'1分钟'/'2026-12'
    folder.mkdir(parents=True)
    with ZipFile(folder/'20261214_1min.zip','w') as z:
        z.writestr(prefix+code+'.csv','时间,代码,开盘价,最高价,最低价,收盘价,成交量,成交额\n'+
            ''.join(f'{day} {t},{prefix}{code},12,12,12,12,1,1200\n' for day,t in
                    [(DAY,'09:31'),(DAY,'09:32'),('2026-12-11','09:33')]))
    assert job.fill_dated_zip(store,code,DAY,due)==(1,0,'readback')
    assert [r['close'] for r in store.read_frequency(code,DAY,'1m')]==[10,12]
    receipt=_source_stamp(store,code,DAY,'1m')
    assert receipt['observed_kind']=='import_time' and receipt['observed_at']==at('18:15').isoformat()
    assert job.fill_dated_zip(store,code,DAY,due)==(0,0,'local')


async def test_resume_archive_without_campaign_creates_full_scope(tmp_path,monkeypatch):
    """Post-close auto-start: no job.lock yet, --resume-archive must create
    the dated full-market scope and run one bounded archive sweep."""
    store=job.ParquetStore(tmp_path/'bars')
    folder=store.root/'_today_repair'/DAY
    clock=at('16:00')
    monkeypatch.setattr(job,'now',lambda:clock)
    async def roster(day):
        return DAY,{CODE}
    async def calendar():
        return [DAY]
    async def connect():
        pass
    async def no_pg(*args):
        return {}
    monkeypatch.setattr(job,'dated_directory',roster)
    monkeypatch.setattr(job,'stored_calendar',calendar)
    monkeypatch.setattr(job,'ParquetStore',lambda *a,**k:store)
    monkeypatch.setattr(job,'Pace',lambda *a,**k:NoDelay())
    monkeypatch.setattr(job.liangmai,'connect',connect)
    monkeypatch.setattr(job.liangmai,'close',connect)
    monkeypatch.setattr(job.engine.__class__,'dispose',lambda self:connect())
    monkeypatch.setattr(job.cal,'read_minutes',no_pg)
    calls=[]
    async def request(code,win,active,**kw):
        calls.append(win)
        return dict(ok=True,data=[wire(code,t) for t in win])
    monkeypatch.setattr(job.watch_minutes,'request',request)
    args=job.parse_args(['--day',DAY,'--resume-archive','--workers','4','--rpm','100'])
    await job.cli(args)
    assert (folder/'job.lock').is_file()
    saved=json.loads((folder/'scope.json').read_bytes())
    assert saved['codes']==[CODE] and saved['through']=='15:00' and saved['skipped']==[]
    checkpoint=json.loads((folder/'checkpoint.json').read_bytes())
    assert checkpoint['state']=='complete' and checkpoint['archive'] is True
    assert len(store.read_frequency(CODE,DAY,'1m'))==240
    assert len(calls)==1 and len(calls[0])==240  # 整日缺口一次拉完


async def test_archive_whole_day_single_wire_and_fallback(tmp_path,monkeypatch):
    """2026-12-14 实测：VIP 单日一次拉全天。归档整日缺口单发；失败回落小时分段。"""
    store=job.ParquetStore(tmp_path/'bars')
    folder=tmp_path/DAY
    folder.mkdir()
    clock=at('16:00')
    monkeypatch.setattr(job,'now',lambda:clock)
    async def no_pg(*args):
        return {}
    monkeypatch.setattr(job.cal,'read_minutes',no_pg)
    waits=[]
    async def fake_sleep(s):
        waits.append(s)
    monkeypatch.setattr(job.asyncio,'sleep',fake_sleep)
    calls=[]
    async def request(code,win,active,**kw):
        calls.append(win)
        return dict(ok=True,data=[wire(code,t) for t in win])
    monkeypatch.setattr(job.watch_minutes,'request',request)
    async def no_suspension(day, codes):
        return set()
    monkeypatch.setattr(job,'suspended',no_suspension)
    await job.run(store,at('15:00'),[CODE],NoDelay(),folder,previous={},workers=4)
    assert len(calls)==1 and len(calls[0])==240  # 一次拉完全天，跨午休
    assert len(store.read_frequency(CODE,DAY,'1m'))==240
    # 单发超时 → 回落小时分段，4 段补齐
    store2=job.ParquetStore(tmp_path/'bars2')
    folder2=tmp_path/'fallback'
    folder2.mkdir()
    calls2=[]
    async def flaky(code,win,active,**kw):
        calls2.append(win)
        if len(calls2)==1:
            return dict(ok=False,code='timeout')
        return dict(ok=True,data=[wire(code,t) for t in win])
    monkeypatch.setattr(job.watch_minutes,'request',flaky)
    await job.run(store2,at('15:00'),[CODE],NoDelay(),folder2,previous={},workers=4)
    assert len(calls2)==5 and len(calls2[0])==240
    assert all(len(w)==60 for w in calls2[1:])
    assert len(store2.read_frequency(CODE,DAY,'1m'))==240
    # 429 不回落（避免放大调用量），留给后续重试轮；共 3 次单发
    store3=job.ParquetStore(tmp_path/'bars3')
    folder3=tmp_path/'rate'
    folder3.mkdir()
    calls3=[]
    async def limited(code,win,active,**kw):
        calls3.append(win)
        return dict(ok=False,code=429,_meta={'retryAfterSeconds':15})
    monkeypatch.setattr(job.watch_minutes,'request',limited)
    await job.run(store3,at('15:00'),[CODE],NoDelay(),folder3,previous={},workers=4)
    assert len(calls3)==3 and all(len(w)==240 for w in calls3)


# ---- 停牌标的的分钟缺口口径 ----

async def test_suspended_reads_snapshot_and_daily_warehouse(monkeypatch):
    """停牌判定：全市场快照 p/v 为 0，或日线仓当日成交量为 0 / 记 suspended。"""
    from app.chart_feed import local_daily

    async def snapshot_zero(day):
        return {'000016', '301639', '000002'}

    monkeypatch.setattr(job, '_snapshot_suspended', snapshot_zero)

    def fake_unified(code, cutoff):
        if code == '600180':   # 日线校验已记 suspended
            return ([dict(t=day, o=1, h=1, l=1, c=1, v=100, a=1000)], {'suspended': {day}})
        if code == '600181':   # 当日成交量 0（无成交）
            return ([dict(t=day, o=1, h=1, l=1, c=1, v=0, a=0)], {})
        if code == '000001':   # 正常成交
            return ([dict(t=day, o=10, h=11, l=9, c=10, v=100, a=1000)], {})
        if code == '000003':   # 日线仓读取异常
            raise RuntimeError('warehouse busy')
        return (None, {})      # 没有日线（如新股）

    monkeypatch.setattr(local_daily, '_unified', fake_unified)
    day = DAY
    result = await job.suspended(day, ['000016', '301639', '000002', '600180', '600181', '000001', '000003', '600199'])
    assert result == {'000016', '301639', '000002', '600180', '600181'}
    assert await job.suspended(day, []) == set()


async def test_archive_excludes_suspended_from_gaps(tmp_path, monkeypatch):
    """停牌票上游返回 0 根是正确的：不进 gaps，单独记 suspended。"""
    store = job.ParquetStore(tmp_path/'bars')
    folder = tmp_path/'susp'
    folder.mkdir()
    clock = at('16:00')
    monkeypatch.setattr(job, 'now', lambda: clock)

    async def no_pg(*args):
        return {}

    monkeypatch.setattr(job.cal, 'read_minutes', no_pg)
    waits = []
    async def fake_sleep(s):
        waits.append(s)
    monkeypatch.setattr(job.asyncio, 'sleep', fake_sleep)

    async def empty(code, win, active, **kw):
        return dict(ok=True, data=[])

    monkeypatch.setattr(job.watch_minutes, 'request', empty)

    async def paused(day, codes):
        return set(codes)          # 本轮唯一代码判为停牌

    monkeypatch.setattr(job, 'suspended', paused)
    await job.run(store, at('15:00'), [CODE], NoDelay(), folder, previous={}, workers=4)
    saved = json.loads((folder/'gaps.json').read_bytes())
    assert saved['missing'] == {} and saved['suspended'] == [CODE]
    checkpoint = json.loads((folder/'checkpoint.json').read_bytes())
    assert checkpoint['incomplete'] == 0 and checkpoint['suspended'] == 1
    assert checkpoint['complete'] == 0
    assert len(store.read_frequency(CODE, DAY, '1m')) == 0
