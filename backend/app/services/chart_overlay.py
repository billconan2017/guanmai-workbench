"""分时对比叠加线：指数分钟涨跌 与 板块聚合线（本地成分等权中位，非官方指数）。

量脉没有「板块指数分钟线」接口（idx_* 只认 000001.SH 这类指数代码，BK 板块代码
会被拒绝），所以板块线由本模块在本地聚合：取当日行业分类下全部成分股，按分钟
对 wb_market_minute 的涨跌幅取中位数（每分钟至少 2 只成员才出点），口径与个股
分时里的「同业样本」一致，只是范围扩到整个板块。指数线直接复用
terminal_evidence 的指数分钟序列（vendor 实时点优先，5 分钟兜底）。
"""
import asyncio
from datetime import datetime
from statistics import median

from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import SH, quote_time

INDEX_NAMES = {'000001': '上证指数', '399001': '深证成指',
               '399006': '创业板指', '899050': '北证50'}
MIN_MEMBERS = 2


async def index_overlay(day, code):
    from app.services.index_charts import index_strip_local
    rows = await index_strip_local(day)
    hit = next((r for r in rows if str(r.get('code')) == str(code)), None)
    if not hit or not hit.get('points'):
        return dict(kind='index', code=code, name=INDEX_NAMES.get(code, code), day=day,
                    status='missing', points={}, reason='当日没有该指数的分钟点位',as_of=None,src_chain=[])
    return dict(kind='index', code=str(code), name=hit.get('name') or INDEX_NAMES.get(code, code),
                day=day, status='ready', points=hit['points'], at=hit.get('at'),
                as_of=hit.get('as_of'),src_chain=hit.get('src_chain',[]),
                last=hit.get('last'), prior=hit.get('prior'), source=hit.get('source'),
                note='指数按自身昨收计算涨跌幅；仅显示实收分钟点位。')


def _sector_points(rows):
    grouped = {}
    for minute, pct in rows:
        if pct is None:
            continue
        hm = minute.astimezone(SH).strftime('%H:%M') if hasattr(minute, 'astimezone') else str(minute)[11:16]
        grouped.setdefault(hm, []).append(float(pct))
    return {hm: round(median(v), 4) for hm, v in sorted(grouped.items()) if len(v) >= MIN_MEMBERS}


async def youzi_sector_overlay(day, name):
    """只读已归档的同花顺板块指数，不能在展示请求内补采。"""
    from app.services import sector_catalog
    from app.services.panel_delivery import cached_sector
    hit = sector_catalog.find(name)
    code = hit['code'] if hit else None
    if not code:
        return None
    # 柚子 1m 只保留最新交易日；全天 240 根 / 5m 全天 48 根。
    # 早先只取 5 根（担心上游 500 拒大窗口），实测 days=240(1m)、days=48(5m) 都正常，
    # 5 根时叠加线几乎看不到分时形态。
    for period, days in (('1', 240), ('5', 48)):
        result = await asyncio.to_thread(cached_sector, code, period, days)
        if not result or not result.get('ok'):
            continue
        rows = [r for r in (result.get('rows') or []) if str(r.get('t') or '').startswith(day)]
        if not rows:
            continue
        base = rows[0].get('prev_close')
        if not base or base <= 0:
            continue
        points = {}
        for r in rows:
            hm = str(r['t'])[11:16]
            if len(hm) == 5 and r.get('close') is not None:
                points[hm] = round((r['close'] / base - 1) * 100, 4)
        if points:
            return dict(kind='sector', name=name, day=day, status='ready', points=points,
                        through=max(points), sector_code=code, source='youzi_sector_kline',
                        as_of=day+'T'+max(points)+':00+08:00',src_chain=['youzi_sector_kline'],
                        unit='pct', period=period,
                        note=f'柚子同花顺板块指数 {name}（{code}）{period}分钟线，按当日首个K线前收盘价算涨跌幅。')
    return None


async def sector_overlay(day, name):
    try:
        youzi_points = await youzi_sector_overlay(day, name)
    except Exception:  # noqa: BLE001
        # 不能静默吞掉：柚子叠加线坏过（UnboundLocalError）却一直只看到本地合成结果。
        import logging
        logging.getLogger(__name__).warning('柚子板块叠加线失败，回落本地聚合 %s', name, exc_info=True)
        youzi_points = None
    if youzi_points:
        return youzi_points
    from app.services.minute_industries import classification
    from app.services.classify import load_day
    archive=await asyncio.to_thread(load_day,day)
    if archive and archive.get('stocks'):
        codes_map={c:v.get('board') for c,v in archive['stocks'].items() if v.get('board_src')!='unclassified'}
        through=archive['day']
    else:
        codes_map, through = await asyncio.to_thread(classification,day)
    members = sorted(c for c, ind in codes_map.items() if ind == name)
    if len(members) < MIN_MEMBERS:
        return dict(kind='sector', name=name, day=day, status='missing', points={},
                    as_of=None,src_chain=[],reason='行业分类里没有该板块的足够成分')
    now = datetime.now(SH)
    async with engine.connect() as c:
        rows = (await c.execute(text("""
            SELECT minute, pct FROM wb_market_minute
            WHERE trade_date=CAST(CAST(:day AS text) AS date) AND code=ANY(CAST(:codes AS text[]))
              AND quality='ok' AND date_trunc('minute',source_at)=minute
              AND price>0 AND prev_close>0 AND pct IS NOT NULL
              AND (minute AT TIME ZONE 'Asia/Shanghai')::date::text=:day AND observed_at<=:now
        """), dict(day=day, codes=members, now=now))).all()
    points = _sector_points(rows)
    if not points:
        return dict(kind='sector', name=name, day=day, status='missing', points={},
                    members=len(members),as_of=None,src_chain=[],reason='当日该板块没有可用的分钟报价')
    return dict(kind='sector', name=name, day=day, status='ready', points=points,
                members=len(members), through=max(points), classification_through=through,
                source='wb_market_minute', unit='pct',
                as_of=day+'T'+max(points)+':00+08:00',src_chain=['wb_market_minute'],
                note=f'本地聚合：{len(members)} 只行业成分等权，逐分钟涨跌幅中位数（每分钟至少 {MIN_MEMBERS} 只有效报价）。不是官方板块指数。')


async def overlay(day, kind, code=None, name=None):
    today = datetime.now(SH).date().isoformat()
    if day > today:
        return dict(kind=kind, day=day, status='missing', points={}, reason='不能读取未来交易日')
    if kind == 'index':
        return await index_overlay(day, code or '')
    if kind == 'sector':
        return await sector_overlay(day, name or code or '')
    return dict(kind=kind, day=day, status='missing', points={}, reason='不支持的叠加类型')
