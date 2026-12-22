"""回放被误拒的收盘定格行情收件（market_snapshot_all）。

2026-12-15 修复前，收盘后 15:35:22 的定格行情会被判为 closed_session_tape /
source_regressed 而丢弃（见 b07cb4a 的 snapshot_circuit 修复）；这条链路的收件
已经归档在 wb_evidence_history.payload.source_packet 里。本模块只挑选其中来自
主源 market_snapshot_all、全部行都属于当日且源时间不早于 15:00 的最新一包，
与现有 wb_evidence 的源时间比较后回放，写入说明保留收件编号。不改写原始历史。
"""
from sqlalchemy import text

from app.database import engine
from app.services.data_evidence import quote_time

MIN_CLOSE = '15:00:00'


def packet_stamp(packet, day):
    """返回该包的源时间（所有行同日的最晚时点）；不合格返回 None。"""
    if not isinstance(packet, list) or not packet:
        return None
    latest = None
    for row in packet:
        if not isinstance(row, dict):
            return None
        stamp = quote_time(row.get('t'))
        if not stamp or stamp.date().isoformat() != day:
            return None
        latest = stamp if latest is None or stamp > latest else latest
    return latest


def closing_candidate(history, day):
    """从被拒收件里挑出最新一包收盘定格（只认主源 market_snapshot_all）。"""
    best = None
    best_stamp = None
    for rec in history or []:
        payload = rec.get('payload')
        if not isinstance(payload, dict):
            continue
        if payload.get('sourceApi') not in (None, 'market_snapshot_all'):
            continue
        packet = payload.get('source_packet')
        stamp = packet_stamp(packet, day)
        if stamp is None or stamp.strftime('%H:%M:%S') < MIN_CLOSE:
            continue
        if best is None or stamp > best_stamp:
            best_stamp = stamp
            best = dict(receipt_id=rec.get('id'), receipt_at=rec.get('fetched_at'),
                        stamp=stamp.isoformat(), packet=packet)
    return best


async def recover(day, apply=False):
    """挑出并（apply=True 时）回放当日收盘定格。返回结果字典。"""
    async with engine.connect() as c:
        history = (await c.execute(text("""
            SELECT id, fetched_at, payload FROM wb_evidence_history
            WHERE trade_date=:d AND api='market_snapshot_all' AND status='error'
              AND payload ? 'source_packet' ORDER BY id"""), {'d': day})).mappings().all()
        row = (await c.execute(text("""
            SELECT status, payload FROM wb_evidence
            WHERE trade_date=:d AND api='market_snapshot_all'"""), {'d': day})).mappings().first()
    candidate = closing_candidate([dict(r) for r in history], day)
    if candidate is None:
        return dict(day=day, status='no_candidate')
    current = packet_stamp(row['payload'] if row else None, day)
    if current and current.isoformat() >= candidate['stamp']:
        return dict(day=day, status='already_latest', current=current.isoformat(),
                    candidate=candidate['stamp'])
    result = dict(day=day, status='candidate', receipt_id=candidate['receipt_id'],
                  stamp=candidate['stamp'],
                  current=current.isoformat() if current else None)
    if not apply:
        return result
    from app.services import workbench as wb
    saved = await wb.save_evidence('market_snapshot_all', day, {
        'ok': True, 'data': candidate['packet'],
        'msg': f"回放归档收件 #{candidate['receipt_id']} 的收盘定格（源时间 {candidate['stamp']}）"})
    return dict(result, status='applied', saved=saved)
