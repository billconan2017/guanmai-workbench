"""柚子 XMIN 第二条本地补洞腿：右标签语义、竞价并入、只补空洞、量纲不换算。

标签定论证据（2026-12-18 午休实测，000586/600519）：
- 静态序列 121 根 09:30..11:30，11:30 bar 有真实成交（左标签会落在午休，不可能）；
- 厂商累计额残差检验证伪左标签（部分分钟成交不可能超过整根 bar）；
- 11:24:44 探测：11:24 bar 冻结、11:25 bar 在长 —— 右标签行为。
"""
import asyncio
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from test_datahub import hub, postgres  # reusable disposable database fixtures

from app.chart_feed import market_minutes as market
from app.chart_feed import sina_minutes, youzi_minutes as yz
from app.services.data_evidence import SH

CODE = '000586'
DAY = '2026-12-18'


def stamp(hm):
    return datetime.fromisoformat(DAY + ' ' + hm).replace(tzinfo=SH)


def bar(hm, o=12.0, h=12.5, l=11.9, c=12.3, v=100.0, a=123000.0, code=CODE):
    return dict(code=code, t=DAY + ' ' + hm + ':00', open=o, high=h, low=l, close=c,
                volume=v, amount=a)


@pytest.fixture(autouse=True)
def _reset():
    yz.reset()
    yield
    yz.reset()


def test_right_labels_published_at_close_and_auction_merged_into_first_minute():
    now = stamp('11:31')
    rows = [bar('09:30', o=12.38, h=12.4, l=12.3, c=12.38, v=62288, a=77112544),
            bar('09:31', o=12.38, h=12.45, l=12.35, c=12.39, v=45213, a=55920243),
            bar('09:32', v=909, a=1126251)]
    out = yz.parse_bars(rows, CODE, DAY, now)
    assert [r['minute'][11:16] for r in out] == ['09:31', '09:32']
    first = out[0]
    # 竞价并入首根连续分钟：量额相加，OHLC 跨两段，收盘仍是连续分钟的
    assert first['volume'] == 62288 + 45213
    assert first['amount'] == 77112544 + 55920243
    assert first['open'] == 12.38 and first['high'] == 12.45 and first['low'] == 12.3
    assert first['price'] == 12.39
    # 发布标签与 sina 腿同约定：minute=source_at=区间结束（柚子右标签本身），
    # SQL 腿减 1 分钟落左标签 09:30（含竞价的首根）。柚子 09:31 bar 覆盖
    # [09:30,09:31)，与 sina 09:30 bar（左标签，含竞价）同区间同落点。
    assert first['source_at'] == first['minute']
    assert out[1]['volume'] == 909  # 手不缩放


def test_opening_auction_missing_leg_keeps_independent_amount():
    out = yz.parse_bars([bar('09:30',v=0,a=50),bar('09:31')], CODE, DAY, stamp('10:00'))
    assert out[0]['volume'] is None and out[0]['amount']==123050


def test_lunch_rechecks_never_add_an_xmin_request(tmp_path):
    job=dict(day=DAY,through='11:30',status='partial',
             missing_codes=['000016','920002','920002','920011','920003','920004','920006'])
    (tmp_path/f'chart-fill-{DAY}-1130.json').write_text(json.dumps(job))
    at=stamp('13:05')
    yz._last_fetch[DAY,'920011']=at
    def picks(n,now=at):
        return yz._lunch_rechecks(DAY,now,['920002'],[CODE]*n,tmp_path)
    assert picks(0)==picks(20)==picks(60)==picks(18,stamp('10:30'))==[]
    assert picks(19)==['920003'] and picks(58)==['920003','920004']


@pytest.mark.parametrize('volume,amount', [(0,0),(11,27456)])
def test_nontraded_indicative_auction_prices_do_not_widen_candle(volume,amount):
    rows=[bar('09:30',o=24.96,h=24.96,l=17.48,c=24.96,v=0,a=0),
          bar('09:31',o=24.96,h=24.96,l=24.96,c=24.96,v=volume,a=amount)]
    first=yz.parse_bars(rows,CODE,DAY,stamp('10:00'))[0]
    assert first['low']==first['high']==24.96 and not first['auction_included']
    assert (first['volume'],first['amount'])==(volume,amount)


async def test_auction_extra_only_goes_to_chart_projection(hub,monkeypatch):
    from app.services import market_minute_archive
    from pathlib import Path
    monkeypatch.setattr(yz,'engine',hub)
    monkeypatch.setattr(market_minute_archive,'archive_path',lambda d:Path('does_not_exist'))
    projected={}
    async def fake_fetch(codes,day,now):
        return {c:yz.parse_bars([bar('09:32',code=c)],c,day,now) for c in codes}
    async def publish(src,api,series,day,now):
        projected.update(series)
    monkeypatch.setattr(yz,'fetch_minutes',fake_fetch)
    monkeypatch.setattr(yz,'publish_public',publish)
    extra='600519'
    assert await yz.fill_codes([CODE,extra],DAY,stamp('10:05'),display_only={extra})==1
    assert set(projected)=={CODE,extra}
    assert await _youzi_minutes(hub,extra)==[]
    assert await _youzi_minutes(hub,CODE)==['09:31']


def test_growing_bar_rejected_and_settle_guard_applied():
    # 11:24:44 探测复现：11:24 已完成、11:25 还在长
    now = stamp('11:24:44')
    out = yz.parse_bars([bar('11:24'), bar('11:25', v=77, a=950000)], CODE, DAY, now)
    assert [r['minute'][11:16] for r in out] == ['11:24']
    # 收盘标签刚到 3 秒：5s 落地余量内仍不收
    assert yz.parse_bars([bar('11:24')], CODE, DAY, stamp('11:24:03')) == []
    assert len(yz.parse_bars([bar('11:24')], CODE, DAY, stamp('11:24:06'))) == 1


def test_lone_auction_dropped_and_invalid_rows_rejected():
    now = stamp('11:31')
    # 只有竞价 bar、没有首根连续分钟：不单独发布
    assert yz.parse_bars([bar('09:30')], CODE, DAY, now) == []
    bad = [bar('09:32', code='600519'),                      # 代码不符
           bar('09:33', l=13.0),                             # low > open/close
           bar('09:34', v=-1),                               # 负量
           bar('09:35', v=0, a=100),                         # 保留金额，缺量不能伪造双零
           dict(bar('09:36'), t=DAY + ' 09:36:30'),          # 带秒
           dict(bar('09:37'), t='2026-12-17 09:37:00'),      # 非当日
           bar('12:00'),                                     # 午休
           bar('09:38', v=None)]                             # 缺量
    out = yz.parse_bars(bad, CODE, DAY, now)
    assert [r['minute'][11:16] for r in out] == ['09:35']
    assert out[0]['volume'] is None and out[0]['amount'] == 100


async def test_fetch_minutes_not_ready_returns_empty(monkeypatch):
    async def not_ready(codes, period='1', date=None):
        return {'ok': False, 'status': 'error', 'reason': '上游异常'}
    monkeypatch.setattr('app.youzi.market.minute', not_ready)
    assert await yz.fetch_minutes([CODE], DAY, stamp('10:00')) == {}


async def test_fill_codes_stores_left_labels_and_only_fills_holes(hub, monkeypatch, tmp_path):
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path / 'minutes_market'))
    monkeypatch.setattr(yz, 'engine', hub)
    now = stamp('10:05')
    # 柚子右标签 T 落库 minute=T-1min（左标签）、source_at=T，与 sina 腿完全同约定：
    # 09:31 bar（含竞价）→ minute 09:30；09:33 bar → minute 09:32。
    # 厂商 ok 行已占左标签 09:31（柚子 09:32 bar 的落点），柚子必须让位。
    async with hub.begin() as conn:
        await conn.execute(text("""
            INSERT INTO wb_market_minute
            (trade_date,minute,code,open,high,low,price,volume,amount,source_at,batch_id,quality,
             first_source_at,first_seen_at,observed_at)
            VALUES (DATE '2026-12-18',TIMESTAMPTZ '2026-12-18 09:31:00+08','000586',
                    12.4,12.5,12.3,12.45,10,124000,TIMESTAMPTZ '2026-12-18 09:31:30+08',
                    '093130','ok',TIMESTAMPTZ '2026-12-18 09:31:30+08',
                    TIMESTAMPTZ '2026-12-18 09:31:31+08',TIMESTAMPTZ '2026-12-18 09:31:31+08')"""))
    rows = [bar('09:30', v=62288, a=77112544), bar('09:31', v=45213, a=55920243),
            bar('09:32', v=909, a=1126251), bar('09:33', v=5887, a=7293993)]

    async def fake_fetch(codes, day, now_):
        return {c: yz.parse_bars(rows, c, day, now_) for c in codes}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch)
    added = await yz.fill_codes([CODE, CODE, 'bad'], DAY, now)
    assert added == 2  # 左标签 09:30（含竞价）与 09:32；09:31 被厂商占位
    async with hub.connect() as conn:
        stored = (await conn.execute(text("""
            SELECT to_char(minute,'HH24:MI'),volume,amount,batch_id,quality,
                   to_char(source_at,'HH24:MI'),to_char(observed_at,'HH24:MI')
            FROM wb_market_minute WHERE trade_date=DATE '2026-12-18' AND code='000586'
              AND batch_id='youzi1m' ORDER BY minute"""))).all()
    assert stored == [('09:30', Decimal('107501'), Decimal('133032787'), 'youzi1m', 'backfill', '09:31', '10:05'),
                      ('09:32', Decimal('5887'), Decimal('7293993'), 'youzi1m', 'backfill', '09:33', '10:05')]
    # 每码 60s 限频：同一 now 重跑不再打上游
    calls = []

    async def spy(codes, day, now_):
        calls.append(codes)
        return {}
    monkeypatch.setattr(yz, 'fetch_minutes', spy)
    assert await yz.fill_codes([CODE], DAY, now) == 0
    assert calls == []
    # 读路径契约：_backfill_row 接受这条腿的行并标注 youzi 来源
    raw = dict(code=CODE, trade_date=date.fromisoformat(DAY), minute=stamp('09:30'),
               open=12.38, high=12.45, low=12.3, price=12.39, volume=Decimal('107501'),
               amount=Decimal('133032787'), source_at=stamp('09:31'), observed_at=now,
               batch_id='youzi1m')
    chart_row = market._backfill_row(raw, now)
    assert chart_row is not None
    assert chart_row['source'] == 'youzi_xmin_1m'
    assert chart_row['time'] == DAY + ' 09:31:00'
    assert chart_row['volume_lots'] == 107501 and chart_row['quality'] == 'backfill'


async def test_fill_codes_skips_when_day_archived(hub, monkeypatch, tmp_path):
    root = tmp_path / 'minutes_market'
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(root))
    monkeypatch.setattr(yz, 'engine', hub)
    from app.services.market_minute_archive import archive_path
    path = archive_path(date.fromisoformat(DAY))
    path.parent.mkdir(parents=True)
    path.write_bytes(b'placeholder')

    async def fake_fetch(codes, day, now_):
        return {CODE: yz.parse_bars([bar('09:31')], CODE, day, now_)}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch)
    assert await yz.fill_codes([CODE], DAY, stamp('10:05')) == 0


async def test_fill_pool_gates_and_shares_candidate_pool(hub, monkeypatch):
    monkeypatch.setattr(yz, 'engine', hub)
    import app.chart_feed.collector as collector
    import app.services.market_session as session

    async def calendar():
        return [DAY]
    monkeypatch.setattr(session, 'stored_calendar', calendar)
    seen = {}

    async def pool(day, now):
        seen['pool'] = (day, now)
        return [CODE]

    async def fill(codes, day, now):
        seen['fill'] = (codes, day, now)
        return 7
    monkeypatch.setattr(sina_minutes, 'pool_codes', pool)
    monkeypatch.setattr(yz, 'fill_codes', fill)
    now = stamp('10:05')
    assert await yz.fill_pool(now) == 7
    assert seen['pool'] == (DAY, now) and seen['fill'] == ([CODE], DAY, now)
    # 午休/周末/非交易日一律不打上游
    assert await yz.fill_pool(stamp('12:00')) == 0
    assert await yz.fill_pool(datetime(2026, 12, 19, 10, 5, tzinfo=SH)) == 0


def test_collector_registers_youzi_minute_fill_job():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / 'app' / 'chart_feed' / 'collector.py'
    text_ = src.read_text(encoding='utf-8')
    assert 'async def youzi_minute_fill' in text_
    assert "id='youzi-minute-fill'" in text_
    assert 'second=45' in text_
    assert 'await youzi_minutes.fill_pool(self.clock())' in text_


def test_provenance_marks_youzi_leg_separately_from_sina():
    from app.chart_feed.minute_provenance import describe
    rows = [dict(minute=stamp('09:30'), source_at=stamp('09:31'), quality='backfill',
                 price=12.39, batch_id='youzi1m', repeat_lag_seconds=0),
            dict(minute=stamp('09:32'), source_at=stamp('09:33'), quality='backfill',
                 price=12.3, batch_id='sina1m', repeat_lag_seconds=0)]
    out = describe(rows)
    assert [p['fill_source'] for p in out['points']] == ['youzi_xmin_1m', 'sina_kline_1m']
    assert all(p['public_fill'] for p in out['points'])
    # 公开腿用收盘标签做展示分钟
    assert out['points'][0]['minute'][11:16] == '09:31'


# ---------------------------------------------------------------------------
# J1 跨腿去重：sina 是主补洞腿，柚子只补 sina 没有的发布分钟。
# 两腿首根都含竞价（sina 左标签 09:30→发布 09:31；柚子右标签 09:31 并入竞价→
# 发布 09:31）。若各落一个标签，竞价量会在相邻两分钟双计（2026-12-18 实测 20 股）。
# 去重键 = sina backfill 行的发布分钟（minute+1min 的 HH:MI），柚子同发布分钟丢弃。
# ---------------------------------------------------------------------------

async def _seed_sina(hub, code, left_hms):
    """按 sina 腿约定预置 backfill 行：minute=左标签，source_at=左标签+1min。"""
    async with hub.begin() as conn:
        for hm in left_hms:
            left = stamp(hm)
            await conn.execute(text("""
                INSERT INTO wb_market_minute
                (trade_date,minute,code,open,high,low,price,volume,amount,source_at,
                 batch_id,quality,first_source_at,first_seen_at,observed_at)
                VALUES (DATE '2026-12-18',:left,:code,12.0,12.5,11.9,12.3,100,123000,
                        :src,'sina1m','backfill',:src,:src,:src)
                ON CONFLICT (trade_date,minute,code) DO NOTHING"""),
                dict(left=left, src=left + timedelta(minutes=1), code=code))


async def _youzi_minutes(hub, code):
    async with hub.connect() as conn:
        rows = (await conn.execute(text("""
            SELECT to_char(minute,'HH24:MI') FROM wb_market_minute
            WHERE trade_date=DATE '2026-12-18' AND code=:code AND batch_id='youzi1m'
            ORDER BY minute"""), dict(code=code))).scalars().all()
    return rows


async def test_cross_leg_dedup_first_bar_overlap(hub, monkeypatch, tmp_path):
    """首根重叠：sina 已拥有发布 09:31（左标签 09:30 含竞价），柚子同发布分钟必须丢弃。"""
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path / 'minutes_market'))
    monkeypatch.setattr(yz, 'engine', hub)
    await _seed_sina(hub, CODE, ['09:30'])
    rows = [bar('09:30', v=62288, a=77112544), bar('09:31', v=45213, a=55920243),
            bar('09:32', v=909, a=1126251)]

    async def fake_fetch(codes, day, now_):
        return {c: yz.parse_bars(rows, c, day, now_) for c in codes}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch)
    added = await yz.fill_codes([CODE], DAY, stamp('10:05'))
    # 柚子发布 09:31（含竞价首根）被 sina 占用 → 丢弃；09:32 落左标签 09:31 保留
    assert added == 1
    assert await _youzi_minutes(hub, CODE) == ['09:31']
    # 竞价量只记一次：全表 09:30/09:31 两个左标签各一行，无同内容双计
    async with hub.connect() as conn:
        first = (await conn.execute(text("""
            SELECT batch_id, volume FROM wb_market_minute
            WHERE trade_date=DATE '2026-12-18' AND code=:c
              AND minute=TIMESTAMPTZ '2026-12-18 09:30:00+08'"""), dict(c=CODE))).all()
    assert first == [('sina1m', Decimal('100'))]


async def test_cross_leg_dedup_mid_overlap_keeps_only_sina_absent(hub, monkeypatch, tmp_path):
    """中段重叠：sina 拥有 09:33/09:35，柚子只补 09:32/09:34/09:36 的空洞。"""
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path / 'minutes_market'))
    monkeypatch.setattr(yz, 'engine', hub)
    await _seed_sina(hub, CODE, ['09:32', '09:34'])  # 发布 09:33/09:35
    rows = [bar(hm, v=100 + i, a=123000 + i) for i, hm in
            enumerate(['09:32', '09:33', '09:34', '09:35', '09:36'])]

    async def fake_fetch(codes, day, now_):
        return {c: yz.parse_bars(rows, c, day, now_) for c in codes}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch)
    added = await yz.fill_codes([CODE], DAY, stamp('10:05'))
    assert added == 3
    # 柚子发布 09:32/09:34/09:36 → 左标签 09:31/09:33/09:35
    assert await _youzi_minutes(hub, CODE) == ['09:31', '09:33', '09:35']


async def test_cross_leg_dedup_no_overlap_all_stored(hub, monkeypatch, tmp_path):
    """无重叠：sina 只有午后发布分钟，柚子早盘行全部保留。"""
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path / 'minutes_market'))
    monkeypatch.setattr(yz, 'engine', hub)
    await _seed_sina(hub, CODE, ['13:05', '13:06'])  # 发布 13:06/13:07
    rows = [bar('09:31', v=500, a=615000), bar('09:32', v=600, a=738000)]

    async def fake_fetch(codes, day, now_):
        return {c: yz.parse_bars(rows, c, day, now_) for c in codes}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch)
    added = await yz.fill_codes([CODE], DAY, stamp('10:05'))
    assert added == 2
    assert await _youzi_minutes(hub, CODE) == ['09:30', '09:31']


async def test_cross_leg_dedup_out_of_order_arrival(hub, monkeypatch, tmp_path):
    """乱序到达：柚子先落 09:34，sina 后到 09:33（发布 09:34 同分钟）——
    ON CONFLICT 谁先落谁拥有，柚子已有行不被覆盖；后续 sweep 柚子不再重复发布。"""
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path / 'minutes_market'))
    monkeypatch.setattr(yz, 'engine', hub)
    rows = [bar('09:34', v=700, a=861000), bar('09:35', v=800, a=984000)]

    async def fake_fetch(codes, day, now_):
        return {c: yz.parse_bars(rows, c, day, now_) for c in codes}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch)
    # 第一轮：sina 尚未落库，柚子发布 09:34/09:35 → 左标签 09:33/09:34
    assert await yz.fill_codes([CODE], DAY, stamp('10:05')) == 2
    # sina 后到：左标签 09:33 已被柚子占用（DO NOTHING），09:34 也被占；
    # 这里模拟 sina 只抢到一个新左标签 09:35（发布 09:36）
    await _seed_sina(hub, CODE, ['09:35'])
    yz.reset()  # 清 60s 限频，模拟下一轮 sweep
    rows2 = [bar('09:34', v=700, a=861000), bar('09:35', v=800, a=984000),
             bar('09:36', v=900, a=1107000)]

    async def fake_fetch2(codes, day, now_):
        return {c: yz.parse_bars(rows2, c, day, now_) for c in codes}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch2)
    added = await yz.fill_codes([CODE], DAY, stamp('10:06'))
    # 09:34/09:35 已存在（PK 冲突跳过），09:36 发布被 sina 占用 → 跨腿去重丢弃
    assert added == 0
    assert await _youzi_minutes(hub, CODE) == ['09:33', '09:34']
    # 柚子先落的行保持 youzi1m 标注，未被 sina 覆盖
    async with hub.connect() as conn:
        owner = (await conn.execute(text("""
            SELECT batch_id FROM wb_market_minute
            WHERE trade_date=DATE '2026-12-18' AND code=:c
              AND minute=TIMESTAMPTZ '2026-12-18 09:33:00+08'"""), dict(c=CODE))).scalar()
    assert owner == 'youzi1m'


async def test_cross_leg_dedup_vendor_ok_rows_do_not_block_youzi(hub, monkeypatch, tmp_path):
    """厂商 ok 行不是 sina backfill：去重只查 sina1m，厂商占位仍由 PK 冲突让位。"""
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path / 'minutes_market'))
    monkeypatch.setattr(yz, 'engine', hub)
    async with hub.begin() as conn:
        await conn.execute(text("""
            INSERT INTO wb_market_minute
            (trade_date,minute,code,open,high,low,price,volume,amount,source_at,
             batch_id,quality,first_source_at,first_seen_at,observed_at)
            VALUES (DATE '2026-12-18',TIMESTAMPTZ '2026-12-18 09:31:00+08','000586',
                    12.4,12.5,12.3,12.45,10,124000,TIMESTAMPTZ '2026-12-18 09:31:30+08',
                    '093130','ok',TIMESTAMPTZ '2026-12-18 09:31:30+08',
                    TIMESTAMPTZ '2026-12-18 09:31:31+08',TIMESTAMPTZ '2026-12-18 09:31:31+08')"""))
    rows = [bar('09:31', v=500, a=615000), bar('09:32', v=600, a=738000),
            bar('09:33', v=700, a=861000)]

    async def fake_fetch(codes, day, now_):
        return {c: yz.parse_bars(rows, c, day, now_) for c in codes}
    monkeypatch.setattr(yz, 'fetch_minutes', fake_fetch)
    added = await yz.fill_codes([CODE], DAY, stamp('10:05'))
    # 发布 09:32→左 09:31 被厂商 ok 占位（PK 跳过）；09:31→左 09:30、09:33→左 09:32 保留
    assert added == 2
    assert await _youzi_minutes(hub, CODE) == ['09:30', '09:32']
