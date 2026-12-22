"""自动盘后复盘报告服务

聚合全部 6 个模块数据，生成结构化盘后复盘报告。
模块数据来源：
  1. 情绪周期 → emotion_cycle
  2. 涨停池 / 强势股池 → limit_up_pool / strong_pool
  3. 跌停池 → limit_down_pool
  4. 炸板池 → broken_board_pool
  5. 龙虎榜 → dragon_tiger
  6. 资金流向 → capital_flow
  7. 风险预警 → risk_alarms
"""
import json
import logging
from datetime import date
from typing import Optional
from sqlalchemy import text
from app.database import engine

log = logging.getLogger("review.service")


# ═══════════════════════ 生成报告 ═══════════════════════

async def generate_review(trade_date: str = None) -> dict:
    result = await generate_review_snapshot(trade_date)
    await _save_report(result["date"], result["report"])
    return result


async def generate_review_snapshot(trade_date: str = None) -> dict:
    """Read local evidence only; no upstream calls or implicit historical fallback."""
    from app.services.data_evidence import SH, report_quality
    from datetime import datetime
    trade_date = trade_date or datetime.now(SH).date().isoformat()
    # Sequential queries keep pressure on the shared connection pool bounded.
    report = {"trade_date": trade_date}
    for name, query in (
        ("emotion_summary", _query_emotion), ("limit_up_analysis", _query_limit_up),
        ("limit_down_analysis", _query_limit_down), ("broken_board_analysis", _query_broken_board),
        ("dragon_tiger_summary", _query_dragon_tiger), ("capital_summary", _query_capital_flow),
        ("strong_stocks", _query_strong_stocks), ("risk_alarms", _query_risk_alarms),
        ("market_overview", _query_market_overview),
    ):
        report[name] = await query(trade_date)
    report["quality"] = report_quality(report)
    report["overall_score"], report["overall_comment"] = _calculate_score(*(
        report[k] for k in ("emotion_summary", "limit_up_analysis", "limit_down_analysis",
                           "broken_board_analysis", "dragon_tiger_summary", "capital_summary", "market_overview")))
    report["generated_at"] = datetime.now(SH).isoformat()
    return {"ok": True, "date": trade_date, "report": report}


# ═══════════════════════ 查询报告 ═══════════════════════

async def query_review(trade_date: str = None) -> dict:
    """查询指定日期的复盘报告"""
    trade_date = trade_date or date.today().isoformat()
    async with engine.begin() as conn:
        result = await conn.execute(text(
            "SELECT * FROM review_reports WHERE trade_date = :d"
        ), {"d": trade_date})
        row = result.first()

    if not row:
        return {"ok": False, "msg": f"{trade_date} 暂无复盘报告，请先生成"}

    report = _row_to_report(row)
    return {"ok": True, "date": trade_date, "report": report}


async def query_review_list(limit: int = 30, offset: int = 0) -> dict:
    """查询复盘报告列表（分页）"""
    async with engine.begin() as conn:
        count_r = await conn.execute(text("SELECT COUNT(*) FROM review_reports"))
        total = count_r.scalar()

        result = await conn.execute(text("""
            SELECT *
            FROM review_reports ORDER BY trade_date DESC LIMIT :l OFFSET :o
        """), {"l": limit, "o": offset})
        rows = []
        for row in result:
            report = _row_to_report(row)
            rows.append({key: report.get(key) for key in ('trade_date','overall_score','overall_comment','created_at')})

    return {"ok": True, "total": total, "items": rows}


# ═══════════════════════ 数据采集层 ═══════════════════════

async def _query_emotion(trade_date: str) -> dict:
    """采集情绪周期"""
    async with engine.begin() as conn:
        r = await conn.execute(text(
            "SELECT * FROM emotion_cycle WHERE trade_date = :d"
        ), {"d": trade_date})
        row = r.first()
    if not row:
        return {"available": False, "msg": "情绪数据未入库"}
    d = dict(row._mapping)
    return {
        "available": True,
        "emotion_score": d.get("emotion_score"),
        "seal_rate": d.get("seal_rate"),
        "cycle_phase": d.get("cycle_phase"),
        "limit_up_count": d.get("limit_up_count"),
        "limit_down_count": d.get("limit_down_count"),
        "height_board": d.get("height_board"),
        "continue_count": d.get("continue_count"),
        "broken_count": d.get("broken_count"),
        "avg_change_pct": d.get("avg_change_pct"),
    }


async def _query_limit_up(trade_date: str) -> dict:
    """采集涨停池"""
    async with engine.begin() as conn:
        r = await conn.execute(text(
            "SELECT * FROM limit_up_pool WHERE trade_date = :d ORDER BY pct_chg DESC"
        ), {"d": trade_date})
        rows = [dict(row._mapping) for row in r]
    count = len(rows)
    if count == 0:
        return {"available": False, "count": 0}

    # 连板统计
    consecutive_map = {}
    for r in rows:
        c = r.get("consecutive") or 1
        consecutive_map[c] = consecutive_map.get(c, 0) + 1

    # 行业分布
    industry_map = {}
    for r in rows:
        ind = r.get("industry") or "未知"
        industry_map[ind] = industry_map.get(ind, 0) + 1

    top_industries = sorted(industry_map.items(), key=lambda x: x[1], reverse=True)[:5]

    return {
        "available": True,
        "count": count,
        "consecutive_distribution": {str(k): v for k, v in sorted(consecutive_map.items(), reverse=True)},
        "top_industries": [{"industry": k, "count": v} for k, v in top_industries],
        "highest_consecutive": max(consecutive_map.keys()) if consecutive_map else 0,
        "samples": rows[:10],
    }


async def _query_limit_down(trade_date: str) -> dict:
    """采集跌停池"""
    async with engine.begin() as conn:
        r = await conn.execute(text(
            "SELECT * FROM limit_down_pool WHERE trade_date = :d ORDER BY pct_chg ASC"
        ), {"d": trade_date})
        rows = [dict(row._mapping) for row in r]
    count = len(rows)
    if count == 0:
        return {"available": False, "count": 0}

    industry_map = {}
    for r in rows:
        ind = r.get("industry") or "未知"
        industry_map[ind] = industry_map.get(ind, 0) + 1
    top_industries = sorted(industry_map.items(), key=lambda x: x[1], reverse=True)[:5]

    return {
        "available": True,
        "count": count,
        "top_industries": [{"industry": k, "count": v} for k, v in top_industries],
        "samples": rows[:10],
    }


async def _query_broken_board(trade_date: str) -> dict:
    """采集炸板池"""
    async with engine.begin() as conn:
        r = await conn.execute(text(
            "SELECT * FROM broken_board_pool WHERE trade_date = :d"
        ), {"d": trade_date})
        rows = [dict(row._mapping) for row in r]
    count = len(rows)
    if count == 0:
        return {"available": False, "count": 0}

    return {
        "available": True,
        "count": count,
        "samples": rows[:10],
    }


async def _query_dragon_tiger(trade_date: str) -> dict:
    """采集龙虎榜"""
    async with engine.begin() as conn:
        r = await conn.execute(text(
            "SELECT * FROM dragon_tiger WHERE trade_date = :d ORDER BY net_amount DESC"
        ), {"d": trade_date})
        rows = [dict(row._mapping) for row in r]
    count = len(rows)
    if count == 0:
        return {"available": False, "count": 0}

    net_buy_total = sum(r.get("net_amount") or 0 for r in rows)
    net_buy_positive = sum(1 for r in rows if (r.get("net_amount") or 0) > 0)

    return {
        "available": True,
        "count": count,
        "net_buy_total": net_buy_total,
        "net_buy_positive_count": net_buy_positive,
        "samples": rows[:10],
    }


async def _query_capital_flow(trade_date: str) -> dict:
    """采集资金流向（板块 + 个股 top10）"""
    async with engine.begin() as conn:
        # 个股主力净流入 top10
        r = await conn.execute(text("""
            SELECT code, name, main_net, super_large_net, large_net, main_pct
            FROM capital_flow WHERE trade_date = :d ORDER BY main_net DESC LIMIT 10
        """), {"d": trade_date})
        top_inflow = [dict(row._mapping) for row in r]

        # 个股主力净流出 top10
        r = await conn.execute(text("""
            SELECT code, name, main_net, super_large_net, large_net, main_pct
            FROM capital_flow WHERE trade_date = :d ORDER BY main_net ASC LIMIT 10
        """), {"d": trade_date})
        top_outflow = [dict(row._mapping) for row in r]

        # 整体统计
        r = await conn.execute(text("""
            SELECT
                COUNT(*) as total,
                SUM(main_net) as total_main_net,
                SUM(super_large_net) as total_super_large,
                SUM(large_net) as total_large,
                COUNT(CASE WHEN main_net > 0 THEN 1 END) as inflow_count,
                COUNT(CASE WHEN main_net < 0 THEN 1 END) as outflow_count
            FROM capital_flow WHERE trade_date = :d
        """), {"d": trade_date})
        stats = r.first()

    if not stats or not stats[0]:
        return {"available": False, "msg": "资金流数据未入库"}

    s = dict(stats._mapping)
    return {
        "available": True,
        "total_stocks": s.get("total", 0),
        "scope": "已采集个股样本，不代表全市场",
        "total_main_net": s.get("total_main_net", 0),
        "total_super_large_net": s.get("total_super_large", 0),
        "total_large_net": s.get("total_large", 0),
        "inflow_count": s.get("inflow_count", 0),
        "outflow_count": s.get("outflow_count", 0),
        "top_inflow": top_inflow,
        "top_outflow": top_outflow,
    }


async def _query_strong_stocks(trade_date: str) -> dict:
    """采集强势股池"""
    async with engine.begin() as conn:
        r = await conn.execute(text("""
            SELECT code, name, pct_chg, amount, turnover, volume_ratio, industry
            FROM strong_pool WHERE trade_date = :d ORDER BY pct_chg DESC
        """), {"d": trade_date})
        rows = [dict(row._mapping) for row in r]
    count = len(rows)
    if count == 0:
        return {"available": False, "count": 0}

    industry_map = {}
    for r in rows:
        ind = r.get("industry") or "未知"
        industry_map[ind] = industry_map.get(ind, 0) + 1

    return {
        "available": True,
        "count": count,
        "industry_distribution": industry_map,
        "samples": rows[:20],
    }


async def _query_risk_alarms(trade_date: str) -> dict:
    """采集风险预警"""
    async with engine.begin() as conn:
        r = await conn.execute(text(
            "SELECT * FROM risk_alarms WHERE trade_date = :d ORDER BY created_at DESC"
        ), {"d": trade_date})
        rows = [dict(row._mapping) for row in r]
    return {"available": bool(rows), "count": len(rows), "items": rows}


async def _query_market_overview(trade_date: str) -> dict:
    """市场概览（v9 I段：家数唯一权威口径 breadth.py，全站同源）。

    优先读 derived/breadth/{date}.json（15:45 finalize 产物）；缺失时从
    wb_evidence.market_snapshot_all 现算（breadth.from_evidence 同一过滤链），
    成交额/均涨幅等统计取同一 payload，与家数同时点同源。
    旧 market_snapshot 表只有 2026-09-17 一天，不再作为近期日期的数据源。
    """
    import asyncio
    from app.services import breadth as breadth_svc, derive
    from app.services.workbench import evidence

    ev = await evidence(trade_date)
    snap = ev.get('market_snapshot_all', {})
    payload = snap.get('payload') if snap.get('status') in ('ready', 'local') else None
    cached = await asyncio.to_thread(derive.read_json, 'breadth', trade_date)
    if cached and cached.get('pool_total'):
        b = cached
    elif payload:
        b = await asyncio.to_thread(breadth_svc.from_evidence, ev, trade_date)
    else:
        return {"available": False, "msg": "快照证据未入库（wb_evidence.market_snapshot_all 缺失）"}

    total = b.get('pool_total') or 0
    rise = b.get('up') or 0
    result = {
        "available": True,
        "total_stocks": total,
        "rise_count": rise,
        "fall_count": b.get('down') or 0,
        "flat_count": b.get('flat') or 0,
        "rise_ratio": round(rise / total * 100, 1) if total else 0,
        "limit_up": b.get('limit_up'),
        "limit_down": b.get('limit_down'),
        "as_of": b.get('as_of'),
        "breadth_caliber": b.get('caliber'),
        "breadth_exclusions": b.get('exclusions'),
        "src_chain": ['breadth.py:v9-I', 'wb_evidence:market_snapshot_all'],
        "breadth_source": 'derived_json' if cached and cached.get('pool_total') else 'evidence_recompute',
    }

    # 成交额/均涨幅/极值：与家数同一 payload、同一过滤链（含身份表校验，重复代码按首行计），
    # 字段缺失如实记 missing，不填 0 冒充。cje=成交额（元）。
    from app.liangmai.parsing import number, snapshot_records, source_date
    from app.services.market_mood import pool
    identities = pool(ev, 'basic_stock_list')
    identities = set(identities) if identities is not None else None
    stats = {'total_amount': 0.0, 'amount_rows': 0, 'pcts': []}
    seen = set()
    for r in snapshot_records(payload):
        code = str(r.get('dm') or r.get('code') or '').split('.')[0]
        if len(code) != 6 or not code.startswith(breadth_svc.PREFIXES):
            continue
        if source_date(r.get('t')) != trade_date:
            continue
        pct = number(r.get('pc'))
        if pct is None or (number(r.get('p')) or 0) <= 0:
            continue
        if identities is not None and code not in identities:
            continue
        if code in seen:
            continue
        seen.add(code)
        stats['pcts'].append(pct)
        amt = number(r.get('cje'))
        if amt is not None:
            stats['total_amount'] += amt
            stats['amount_rows'] += 1
    pcts = stats['pcts']
    result["total_amount_yi"] = round(stats['total_amount'] / 1e8, 2) if stats['amount_rows'] else None
    result["amount_coverage"] = {'rows': stats['amount_rows'], 'pool_total': len(seen)}
    result["avg_pct_chg"] = round(sum(pcts) / len(pcts), 2) if pcts else None
    result["max_pct_chg"] = round(max(pcts), 2) if pcts else None
    result["min_pct_chg"] = round(min(pcts), 2) if pcts else None
    return result


# ═══════════════════════ 综合评分 ═══════════════════════

def _calculate_score(emotion, limit_up, limit_down, broken_board, dragon, capital, overview) -> tuple:
    """Descriptive heuristic; absent evidence must never become a neutral score."""
    required = ((emotion, '情绪'), (limit_up, '涨停池'), (limit_down, '跌停池'),
                (broken_board, '炸板池'), (dragon, '龙虎榜'), (capital, '资金'), (overview, '快照'))
    missing = [name for module, name in required if not module.get('available')]
    if emotion.get('available') and emotion.get('emotion_score') is None:
        missing.append('情绪分')
    if capital.get('available') and capital.get('total_main_net') is None:
        missing.append('资金净额')
    if missing:
        return None, '数据待补齐，暂不评分：' + '、'.join(missing)
    score = 50  # 基准分
    factors = []

    # 涨跌比 (+/- 15分)
    if overview.get("available"):
        ratio = overview.get("rise_ratio", 50)
        delta = (ratio - 50) * 0.3
        score += delta
        factors.append(f"涨跌比{ratio}%({'偏多' if delta > 0 else '偏空'})")

    # 情绪分 (+/- 10分)
    if emotion.get("available"):
        es = emotion.get("emotion_score")
        delta = (es - 50) * 0.2
        score += delta
        factors.append(f"情绪{es}分({emotion.get('cycle_phase', '')})")

    # 涨停数量 (+/- 8分)
    if limit_up.get("available"):
        lu = limit_up.get("count", 0)
        if lu >= 80:
            score += 8
        elif lu >= 50:
            score += 5
        elif lu >= 30:
            score += 2
        elif lu < 15:
            score -= 5
        factors.append(f"涨停{lu}只")

    # 跌停数量 (-分)
    if limit_down.get("available"):
        ld = limit_down.get("count", 0)
        if ld >= 30:
            score -= 10
        elif ld >= 15:
            score -= 5
        elif ld >= 5:
            score -= 2
        factors.append(f"跌停{ld}只")

    # 炸板 (-分)
    if broken_board.get("available"):
        bb = broken_board.get("count", 0)
        if bb >= 20:
            score -= 5
        elif bb >= 10:
            score -= 2
        factors.append(f"炸板{bb}只")

    # 龙虎榜 (+/- 5分)
    if dragon.get("available"):
        net = dragon.get("net_buy_total", 0)
        if net > 0:
            score += 3
        else:
            score -= 3
        factors.append(f"龙虎榜净{'买' if net > 0 else '卖'}")

    # 资金流向 (+/- 5分)
    if capital.get("available"):
        main_net = capital.get("total_main_net", 0)
        if main_net > 0:
            score += 3
        else:
            score -= 3
        factors.append(f"已采集样本主力净{'流入' if main_net > 0 else '流出'}")

    # 限制范围
    score = max(0, min(100, score))

    # 生成评语
    if score >= 80:
        comment = "强势，情绪高涨，市场赚钱效应好"
    elif score >= 65:
        comment = "偏强，多数个股上涨，题材活跃"
    elif score >= 50:
        comment = "中性，多空均衡，结构性行情"
    elif score >= 35:
        comment = "偏弱，赚钱效应差，注意风险"
    else:
        comment = "弱势，情绪低迷，建议观望"

    return round(score, 1), f"{comment} | {'，'.join(factors[:4])}"


# ═══════════════════════ 持久化 ═══════════════════════

async def _save_report(trade_date: str, report: dict):
    """写入/更新报告"""
    from fastapi.encoders import jsonable_encoder
    report = jsonable_encoder(report)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM review_reports WHERE trade_date = :d"), {"d": trade_date})
        await conn.execute(text("""
            INSERT INTO review_reports
                (trade_date, market_overview, emotion_summary, limit_up_analysis,
                 limit_down_analysis, broken_board_analysis, dragon_tiger_summary,
                 capital_summary, strong_stocks, risk_alarms, overall_score, overall_comment, raw_data)
            VALUES
                (:trade_date, :market_overview, :emotion_summary, :limit_up_analysis,
                 :limit_down_analysis, :broken_board_analysis, :dragon_tiger_summary,
                 :capital_summary, :strong_stocks, :risk_alarms, :overall_score, :overall_comment, :raw_data)
        """), {
            "trade_date": trade_date,
            "market_overview": json.dumps(report["market_overview"], ensure_ascii=False),
            "emotion_summary": json.dumps(report["emotion_summary"], ensure_ascii=False),
            "limit_up_analysis": json.dumps(report["limit_up_analysis"], ensure_ascii=False),
            "limit_down_analysis": json.dumps(report["limit_down_analysis"], ensure_ascii=False),
            "broken_board_analysis": json.dumps(report["broken_board_analysis"], ensure_ascii=False),
            "dragon_tiger_summary": json.dumps(report["dragon_tiger_summary"], ensure_ascii=False),
            "capital_summary": json.dumps(report["capital_summary"], ensure_ascii=False),
            "strong_stocks": json.dumps(report["strong_stocks"], ensure_ascii=False),
            "risk_alarms": json.dumps(report["risk_alarms"], ensure_ascii=False),
            "overall_score": report["overall_score"],
            "overall_comment": report["overall_comment"],
            "raw_data": json.dumps(report, ensure_ascii=False),
        })


def _row_to_report(row) -> dict:
    """数据库行 → 报告 dict"""
    d = dict(row._mapping)
    fields = [
        "market_overview", "emotion_summary", "limit_up_analysis",
        "limit_down_analysis", "broken_board_analysis", "dragon_tiger_summary",
        "capital_summary", "strong_stocks", "risk_alarms",
    ]
    report = {"trade_date": d["trade_date"]}
    for f in fields:
        raw = d.get(f)
        try:
            report[f] = json.loads(raw) if raw else None
        except (json.JSONDecodeError, TypeError):
            report[f] = raw
    from app.services.data_evidence import report_quality
    report["quality"] = report_quality(report)
    # Old saved reports are re-evaluated from their own frozen evidence.
    report["overall_score"], report["overall_comment"] = _calculate_score(*(report.get(k) or {} for k in (
        "emotion_summary", "limit_up_analysis", "limit_down_analysis", "broken_board_analysis",
        "dragon_tiger_summary", "capital_summary", "market_overview")))
    report["created_at"] = str(d.get("created_at", ""))
    return report
