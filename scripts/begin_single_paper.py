"""One-time local paper account cutover; requires a byte-equivalent JSONB backup."""
import argparse
import asyncio
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import text
from app.database import engine
from app.services import order_ledger, paper_periods
from app.services.data_evidence import SH
from app.services.market_session import session_state, stored_calendar


async def execute(path, *, apply=False):
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError('需要仅账户所有者可读的私有备份')
    backup = path.read_text()
    now = datetime.now(SH)
    day = now.date().isoformat()
    calendar = await stored_calendar()
    session = session_state(day, calendar)
    if session['state'] == 'unknown' or not session['next_trade_date']:
        raise RuntimeError('未核验下一个交易日')
    if session['is_trade_day'] and now.strftime('%H:%M') >= '09:00':
        raise RuntimeError('已进入交易日执行期，请在休市日或开盘准备前切换')
    async with engine.begin() as c:
        if not await c.scalar(text('SELECT pg_try_advisory_xact_lock(889910000)')):
            raise RuntimeError('账户正在处理其他任务')
        previous = await c.scalar(text('SELECT state FROM wb_sim_account WHERE id=1 FOR UPDATE'))
        if not previous:
            raise RuntimeError('没有找到当前账户')
        if previous['rules'].get('allocation') == paper_periods.SINGLE:
            return dict(status='already_active', started_at=previous['started_at'])
        if not await c.scalar(text('SELECT state=CAST(:old AS jsonb) FROM wb_sim_account WHERE id=1'),
                              dict(old=backup)):
            raise RuntimeError('备份和当前交易档案不一致')
        if await c.scalar(text("""SELECT EXISTS(SELECT 1 FROM wb_sim_days WHERE day>=:d)
            OR EXISTS(SELECT 1 FROM wb_sim_audit WHERE day>=:d)
            OR EXISTS(SELECT 1 FROM wb_paper_signals WHERE trade_date>=:d)
            OR EXISTS(SELECT 1 FROM order_record WHERE account_id=1 AND trade_date>=:d)"""),dict(d=day)):
            raise RuntimeError('切换日已有交易、执行或候选记录')
        current = paper_periods.new_single_period(previous, now)
        if not (await order_ledger.ledger_consistency(c, current))['consistent']:
            raise RuntimeError('历史成交流水核对失败')
        if apply:
            # Attach the original JSONB directly. Do not regenerate old fills or rewrite days.
            payload = {k:v for k,v in current.items() if k!='prior_account'}
            ok = await c.scalar(text("""UPDATE wb_sim_account
                SET state=CAST(:cur AS jsonb)||jsonb_build_object('prior_account',state),updated_at=now()
                WHERE id=1 RETURNING (state->'prior_account')=CAST(:old AS jsonb)"""),
                dict(cur=json.dumps(payload),old=backup))
            if not ok:
                raise RuntimeError('历史账户存档核对失败，已回滚')
        return dict(status='activated' if apply else 'dry_run', cash=current['cash'],
                    start=current['started_at'], next=session['next_trade_date'],
                    previous_fills=len(previous['orders']), previous_cash=previous['cash'])


async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--backup',type=Path,required=True)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    try:
        print(json.dumps(await execute(args.backup,apply=args.apply),ensure_ascii=False))
    finally:
        await engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
