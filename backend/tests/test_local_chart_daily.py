from datetime import datetime
import json
import sqlite3

import pytest

from app.chart_feed import local_daily as daily
from app.services.data_evidence import SH

DAYS = ('2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04',
        '2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10')
NOW = datetime(2026,12,9,13,45,tzinfo=SH)


def bar(d, price):
    return dict(t=d,o=price,h=price+1,l=price-1,c=price+.5,pc=price-1,v=10,a=100,sf=0)


@pytest.fixture
def warehouse(monkeypatch, tmp_path):
    monkeypatch.setattr(daily.daily_warehouse, 'ROOT', tmp_path)
    monkeypatch.setenv('GUANMAI_DAILY_CSV_ROOT',str(tmp_path))
    monkeypatch.setenv('GUANMAI_CHART_ROOT',str(tmp_path))
    path = tmp_path/'daily_unified.sqlite3'
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE series(code TEXT PRIMARY KEY, adjustment TEXT,fetched_at TEXT,endpoint TEXT,payload TEXT);
        CREATE TABLE series_windows(id INTEGER PRIMARY KEY,code TEXT,fetched_at TEXT,endpoint TEXT,payload TEXT);
    """)
    async def calendar():
        return DAYS
    async def evidence(code,signal):
        assert code=='000555'
        return {'limit_prices:'+code: {'status':'ready','payload':[dict(t=signal,h=12,l=10)]}}
    async def no_archive(*args):
        return None, None
    monkeypatch.setattr(daily, 'local_calendar', calendar)
    monkeypatch.setattr(daily, '_evidence', evidence)
    monkeypatch.setattr(daily, '_archived_daily', no_archive)
    yield db
    db.close()


def save(db, rows, adjust='f'):
    with db:
        db.execute('INSERT INTO series VALUES(?,?,?,?,?)',
                   ('000555',adjust,NOW.isoformat(),'kline_history',json.dumps(rows)))


async def test_historical_signal_and_latest_each_read_the_same_version_at_their_own_cutoff(warehouse):
    save(warehouse,[bar(d,10+i) for i,d in enumerate(DAYS)])
    latest = await daily.local_daily('000555',DAYS[3],'day','latest',NOW)
    signal = await daily.local_daily('000555',DAYS[3],'day','signal',NOW)
    assert [r['t'] for r in latest['items']]==list(DAYS[:6])
    assert [r['t'] for r in signal['items']]==list(DAYS[:3])
    assert latest['limits']['upper']==12 and latest['limits']['date']==DAYS[3]
    assert latest['adjustment']==signal['adjustment']=='前复权'


@pytest.mark.parametrize('period', ['day','week','month','year'])
async def test_newer_verified_version_surfaces_exact_gaps_for_daily_and_derived(warehouse,monkeypatch,period):
    save(warehouse,[bar(d,100) for d in DAYS[:2]])
    async def archived(*args):
        return ([bar(d,20+i) for i,d in enumerate(DAYS[:3])],NOW.isoformat()), DAYS[3]
    monkeypatch.setattr(daily, '_archived_daily', archived)
    body = await daily.local_daily('000555',DAYS[3],period,'latest',NOW)
    assert body['end']==DAYS[2] and body['status']=='partial'
    assert body['gaps']==dict(missing_days=list(DAYS[3:6]),missing_times=[],count=3)
    assert body['items'][0]['o']==20
    if period!='day':
        assert body['items'][0]['sessions']==3 and body['items'][0]['v']==30
        assert body['items'][0]['source']=='daily' and body['local_only']


async def test_unverified_legacy_basis_does_not_enter_adjusted_chart(warehouse):
    save(warehouse, [bar(DAYS[0],100)], adjust='n')
    body = await daily.local_daily('000555',DAYS[3],'day','latest',NOW)
    assert body['items']==[] and body['gaps']['missing_days']==list(DAYS[:6])


async def test_future_window_never_displaces_historical_version(warehouse):
    save(warehouse,[bar(d,10) for d in DAYS[:3]])
    with warehouse:
        warehouse.execute('INSERT INTO series_windows(code,fetched_at,endpoint,payload) VALUES(?,?,?,?)',
            ('000555',NOW.isoformat(),'kline_history',json.dumps([bar(DAYS[5],99)])))
    signal = await daily.local_daily('000555',DAYS[3],'day','signal',NOW)
    assert len(signal['items'])==3 and signal['items'][0]['c']==10.5


@pytest.mark.parametrize('period', ['day','week'])
async def test_certified_suspension_has_no_expected_candle(warehouse,period):
    save(warehouse,[bar(d,10) for d in DAYS[:6] if d!=DAYS[1]])
    with warehouse:
        warehouse.executescript('CREATE TABLE checks(code TEXT, checked_at TEXT, detail TEXT)')
        warehouse.execute('INSERT INTO checks VALUES(?,?,?)',('000555',NOW.isoformat(),
            json.dumps(dict(suspended=[DAYS[1]],pre_listing=[]))))
    result = await daily.local_daily('000555',DAYS[3],period,'latest',NOW)
    assert result['gaps']['count']==0 and result['status']=='ready'
    if period=='day':
        assert result['coverage']['present']==result['coverage']['expected']==5


async def test_stock_csv_extends_early_signal_with_one_adjustment_revision(warehouse,tmp_path):
    save(warehouse,[bar(DAYS[5],99)])
    folder = tmp_path/'000555'
    folder.mkdir()
    (folder/'000555_daily_qfq.csv').write_text(
        '日期,股票代码,开盘,收盘,最高,最低,成交量,成交额,涨跌额\n'
        '2026-12-01,000555,10,10.4,11,9,10,100,0.4\n'
        '2026-12-02,000555,10.4,11,11,10,20,200,0.6\n'
        '2026-12-03,000555,11,12,13,11,30,330,1\n',encoding='utf-8-sig')
    early = await daily.local_daily('000555',DAYS[2],'day','signal',NOW)
    assert early['source_kind']=='managed_history' and early['adjustment']=='前复权'
    assert [r['t'] for r in early['items']]==list(DAYS[:2])
    assert early['items'][-1]['pc']==10.4
    latest = await daily.local_daily('000555',DAYS[3],'day','latest',NOW)
    assert [r['c'] for r in latest['items']]==[99.5]


def snapshot(period, rows, *, view='latest', adjust='前复权', cutoff=DAYS[6], day=DAYS[6]):
    payload = dict(view=view,adjustment=adjust,signal_date=day,bar_cutoff_exclusive=cutoff,items=rows)
    if period!='day':
        payload['period']=period
    daily.PeriodStore().write('000555',period,day,payload,source='local',source_api='kline_history',
                              fetched_at=NOW.replace(hour=9).isoformat())


async def test_daily_empty_warehouse_uses_verified_snapshot_and_recomputes_holes(warehouse):
    snapshot('day',[bar(d,10) for d in DAYS[:4]])
    result = await daily.local_daily('000555',DAYS[6],'day','latest',NOW)
    assert result['source_kind']=='period_cache' and result['end']==DAYS[3]
    assert result['gaps']==dict(missing_days=list(DAYS[4:6]),missing_times=[],count=2)
    assert result['cache']['stale'] and result['cache']['refreshed_at']==NOW.replace(hour=9).isoformat()


@pytest.mark.parametrize('unsafe',['future','wrong_view','basis','symbol'])
async def test_stored_snapshot_cannot_disclose_future_wrong_symbol_or_basis(warehouse,unsafe):
    from shutil import copyfile
    view = 'signal' if unsafe=='wrong_view' else 'latest'
    snapshot('day',[bar(d,10) for d in DAYS[:(7 if unsafe=='future' else 4)]],
             adjust='n' if unsafe=='basis' else 'f')
    code = '000555'
    if unsafe=='symbol':
        code='600198'
        store=daily.PeriodStore()
        target=store.path(code,'day',DAYS[6])
        target.parent.mkdir(parents=True)
        copyfile(store.path('000555','day',DAYS[6]),target)
        # The rest of the test fixture is symbol-specific; exercise the physical identity check directly.
        assert daily._render_fallback(code,DAYS[6],'day',view,DAYS[6],DAYS,{}, {},NOW) is None
        return
    result=await daily.local_daily(code,DAYS[6],'day',view,NOW)
    assert result['items']==[]


@pytest.mark.parametrize('ambiguous',[False,True])
async def test_cached_week_accepts_only_verifiable_session_coverage(warehouse,ambiguous):
    candle=dict(bar(DAYS[3],10),period_start='2026-11-30',period_end='2026-12-06',
                first_trade_date=DAYS[0],sessions=2 if ambiguous else 4,source='daily')
    snapshot('week',[candle])
    result=await daily.local_daily('000555',DAYS[6],'week','latest',NOW)
    if ambiguous:
        assert result['items']==[]
    else:
        assert result['items']==[candle] and result['gaps']['missing_days']==list(DAYS[4:6])


def test_extend_history_requires_matching_prices_on_twenty_dates():
    from datetime import timedelta, date
    dates = [(date(2025,1,1)+timedelta(days=i)).isoformat() for i in range(50)]
    earlier = ([bar(d,10) for d in dates[:40]], 'old')
    current = ([bar(d,10) for d in dates[10:]], 'new')
    joined, alternate = daily.extend_history(current,[earlier])
    assert [b['t'] for b in joined[0]] == dates and alternate is None
    earlier[0][21]['h'] += .01
    separate, alternate = daily.extend_history(current,[earlier])
    assert separate == current and alternate == earlier


def test_auditable_negative_qfq_is_chart_only(tmp_path, monkeypatch):
    monkeypatch.setenv('GUANMAI_DAILY_CSV_ROOT',str(tmp_path))
    path=tmp_path/'000555'/'000555_daily_qfq.csv'
    path.parent.mkdir()
    path.write_text('日期,股票代码,开盘,最高,最低,收盘,成交量,成交额,涨跌额\n1998-03-02,000555,-3.5,-3,-4,-3.2,50,1000,0.3\n')
    assert daily._archive_csv('000555','2026-12-10',None) is None
    assert daily._archive_csv('000555','2026-12-10',None,extended=True)[0][0]['c']==-3.2


async def test_explicit_exchange_listing_removes_only_pre_ipo_gaps(warehouse,monkeypatch,tmp_path):
    master=tmp_path/'股票列表.csv'
    master.write_text('TS代码,股票代码,交易所代码,上市日期\n000555.SZ,000555,SZSE,20261203\n')
    monkeypatch.setenv('GUANMAI_LISTING_CSV',str(master))
    save(warehouse,[bar(DAYS[2],10),bar(DAYS[4],12)])
    out=await daily.local_daily('000555',DAYS[5],'day','signal',NOW)
    assert out['coverage']['listing_date']==DAYS[2]
    assert out['coverage']['listing_source']=='local_exchange_stock_master'
    assert out['coverage']['pre_listing_excluded']==2
    assert out['gaps']['missing_days']==[DAYS[3]]


def test_listing_lookup_ignores_mismatched_identity_conflict_and_rereads_replaced_file(monkeypatch,tmp_path):
    from app.chart_feed.listing_dates import listed_at
    master=tmp_path/'stocks.csv';monkeypatch.setenv('GUANMAI_LISTING_CSV',str(master))
    monkeypatch.setenv('GUANMAI_IPO_STORE',str(tmp_path/'empty'))
    header='TS代码,股票代码,交易所代码,上市日期\n'
    master.write_text(header+'920001.BJ,920001,BSE,20221227\n000001.SH,000001,SZSE,19910403\n')
    assert listed_at('920001')=='2022-12-27' and listed_at('000001') is None
    master.write_text(master.read_text()+'920001.BJ,920001,BSE,20211227\n')
    assert listed_at('920001') is None

def test_verified_ipo_calendar_accepts_actual_listing_date_only(tmp_path,monkeypatch):
    from app.chart_feed.listing_dates import listing_evidence,save_ipo_dates
    monkeypatch.setenv('GUANMAI_LISTING_CSV',str(tmp_path/'missing'))
    monkeypatch.setenv('GUANMAI_IPO_STORE',str(tmp_path/'ipo.json'))
    rows=[{'zqdm':'001381','sgrq':'2026-10-19','ssrq':'2026-11-03'},
          {'zqdm':'001246','sgrq':'2026-09-18','zqjkrq':'2026-09-22','ssrq':None}]
    assert save_ipo_dates(rows,'2026-12-11T10:00:00+08:00')
    assert listing_evidence('001381')==('2026-11-03','basic_ipo_calendar')
    assert listing_evidence('001246')==(None,None)


async def test_single_packet_signed_chart_does_not_reprice_trading_warehouse(warehouse, tmp_path):
    from app.chart_feed import signed_daily
    from app.services import qfq_rebuild
    positive = [bar(DAYS[-2], 18), bar(DAYS[-1], 19)]
    save(warehouse, positive)
    original = warehouse.execute('select payload from series').fetchone()
    raw = [bar(day, price) for day, price in zip(DAYS, [-3, -1, 0, 1, 8, 12, 17, 18])]
    stored, suspended = qfq_rebuild.checked_rows(raw, '000555', DAYS[-1], allow_chart_signed=True)
    args = ('000555', stored, suspended, set(DAYS), set(DAYS), NOW.isoformat(), DAYS[-1], 'kline_vip_history')
    assert signed_daily.publish(*args) == len(DAYS)
    chart = await daily.local_daily('000555', DAYS[-1], 'day', 'signal', NOW)
    assert chart['chart_revision']['usage'] == 'chart_only'
    assert chart['chart_revision']['through'] == DAYS[-1]
    assert chart['source_kind'] == 'chart_qfq_packet' and chart['signed_adjusted_prices']
    assert chart['items'][0]['c'] == -2.5 and chart['end'] < DAYS[-1]
    assert warehouse.execute('select payload from series').fetchone() == original
    del stored[DAYS[1]]
    with pytest.raises(ValueError, match='partial_single_vintage'):
        signed_daily.publish(*args)
    assert len(signed_daily.read('000555')[0][0]) == len(DAYS)


@pytest.mark.parametrize('edit', [
    {'o': -3.1, 'l': 2}, {'v': -1}, {'a': float('nan')},
    {'interval':'5'}, {'t':'2026-13-01'}, {'cq':'b'}, {'full_code':'600198.SH'},
])
def test_chart_only_revision_rejects_invalid_bars(edit):
    from app.services.qfq_rebuild import checked_rows
    raw=[bar(DAYS[0], -6), {**bar(DAYS[1], -2), **edit}]
    with pytest.raises(ValueError):
        checked_rows(raw, '000555', DAYS[-1], allow_chart_signed=True)


def _weekday_span(start,count):
    from datetime import timedelta
    out=[];d=datetime.fromisoformat(start)
    while len(out)<count:
        if d.weekday()<5:out.append(d.strftime('%Y-%m-%d'))
        d+=timedelta(days=1)
    return out


async def test_fresh_short_tail_joins_corroborated_long_window(warehouse,monkeypatch):
    # Production shape: the daily collector refreshes only the newest two sessions
    # into series, while the verified long history lives in series_windows.
    long_days=[d for d in _weekday_span('2026-09-01',120) if d<=DAYS[-2]]
    assert long_days[-1]==DAYS[-2]
    window=[bar(d,10) for d in long_days]
    tail=[bar(DAYS[-2],10),bar(DAYS[-1],10)]
    with warehouse:
        warehouse.execute('INSERT INTO series_windows(code,fetched_at,endpoint,payload) VALUES(?,?,?,?)',
                          ('000555','2026-12-09T15:00:00+08:00','kline_vip_history',json.dumps(window)))
    save(warehouse,tail)
    async def calendar():
        return tuple(sorted(set(long_days)|set(DAYS)))
    monkeypatch.setattr(daily,'local_calendar',calendar)
    body=await daily.local_daily('000555',DAYS[-1],'day','latest',datetime(2026,12,10,16,0,tzinfo=SH))
    assert body['items'][0]['t']==long_days[0] and body['items'][-1]['t']==DAYS[-1]
    assert len(body['items'])==len(long_days)+1


async def test_short_tail_with_conflicting_overlap_never_joins(warehouse,monkeypatch):
    long_days=[d for d in _weekday_span('2026-09-01',120) if d<=DAYS[-2]]
    assert long_days[-1]==DAYS[-2]
    window=[bar(d,10) for d in long_days]
    tail=[bar(DAYS[-2],99),bar(DAYS[-1],99)]  # different qfq vintage
    with warehouse:
        warehouse.execute('INSERT INTO series_windows(code,fetched_at,endpoint,payload) VALUES(?,?,?,?)',
                          ('000555','2026-12-09T15:00:00+08:00','kline_vip_history',json.dumps(window)))
    save(warehouse,tail)
    async def calendar():
        return tuple(sorted(set(long_days)|set(DAYS)))
    monkeypatch.setattr(daily,'local_calendar',calendar)
    body=await daily.local_daily('000555',DAYS[-1],'day','latest',datetime(2026,12,10,16,0,tzinfo=SH))
    assert [b['t'] for b in body['items']]==[DAYS[-2],DAYS[-1]]
    assert body['items'][0]['c']==99.5


def split_cash_vintage(db, *, mismatch=False):
    # The vendor refreshes the day before ex-date and ex-date, leaving an
    # older qfq vintage in the primary store.
    save(db, [bar(d, 100 + i) for i, d in enumerate(DAYS[:5])])
    tail = [bar(DAYS[4], 102), {**bar(DAYS[5], 106), 'pc':102.5}]
    if mismatch:
        tail[0]['h'] += .01
    with db:
        db.execute('INSERT INTO series_windows(code,fetched_at,endpoint,payload) VALUES(?,?,?,?)',
                   ('000555', NOW.isoformat(), 'kline_vip_history', json.dumps(tail)))


@pytest.mark.parametrize('period', ['day','week','month','year'])
async def test_latest_chart_joins_confirmed_cash_action_without_changing_store(warehouse,monkeypatch,period):
    split_cash_vintage(warehouse)
    monkeypatch.setattr(daily, '_cash_event', lambda *_: dict(day=DAYS[5], amount=2., received_at=NOW.isoformat()))
    body = await daily.local_daily('000555',DAYS[6],period,'latest',NOW)
    assert body['cash_adjustment']['usage']=='chart_only' and body['status']=='ready'
    assert body['start']==DAYS[0] and body['end']==DAYS[5] and body['gaps']['count']==0
    assert body['items'][0]['o']==98 and body['items'][-1]['c']==106.5
    if period=='day':
        assert body['items'][0]['pc']==97 and body['items'][0]['v']==10
        assert body['items'][-2]['c']==body['items'][-1]['pc']
    else:
        assert sum(b['sessions'] for b in body['items'])==6
    revision,_=daily._unified('000555',DAYS[6])
    assert len(revision[0])==2
    assert json.loads(warehouse.execute('SELECT payload FROM series').fetchone()[0])[0]['o']==100


@pytest.mark.parametrize('period', ['day','week','month','year'])
async def test_disagreement_on_one_high_keeps_leading_gaps_in_all_periods(warehouse,monkeypatch,period):
    split_cash_vintage(warehouse, mismatch=True)
    monkeypatch.setattr(daily, '_cash_event', lambda *_: dict(day=DAYS[5], amount=2.))
    body = await daily.local_daily('000555',DAYS[6],period,'latest',NOW)
    assert body['status']=='partial' and body['gaps']['missing_days']==list(DAYS[:4])
    assert body['start']==DAYS[4] and 'cash_adjustment' not in body


async def test_signal_never_reprices_using_later_actions(warehouse,monkeypatch):
    split_cash_vintage(warehouse)
    monkeypatch.setattr(daily, '_cash_event', lambda *_: pytest.fail('event lookup in signal mode'))
    body = await daily.local_daily('000555',DAYS[6],'day','signal',NOW)
    assert body['start']==DAYS[4] and body['count']==2


def test_cash_event_refuses_unverified_terms_and_future_receipts(warehouse,monkeypatch):
    from app.services import fuyao_daily as ref
    index=dict(received_at=NOW.isoformat(),conflicts=[],index='test.parquet')
    manifest=dict(day=DAYS[5], datasets={ref.EVENTS:index})
    event=dict(currency='CNY',per_share_bonus=0,allotment_ratio=0,
               dividend_per_share=2.,ex_date_ms=ref._ms(DAYS[5]))
    monkeypatch.setattr(ref,'status',lambda:manifest)
    monkeypatch.setattr(ref,'_slice',lambda *_:[event])
    args=('000555',DAYS[4],DAYS[5],NOW)
    assert daily._cash_event(*args)['amount']==2
    event['per_share_bonus']=.1
    assert daily._cash_event(*args) is None
    event['per_share_bonus']=0
    index['conflicts']=[dict(thscode='000555.SZ',day=DAYS[5])]
    assert daily._cash_event(*args) is None
    index['conflicts']=[]
    index['received_at']=NOW.replace(hour=14).isoformat()
    assert daily._cash_event(*args) is None
