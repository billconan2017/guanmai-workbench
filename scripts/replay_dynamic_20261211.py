"""Read-only replay of the 2026-12-11 morning_dynamic_v2 candidates.

Uses the fixed gate logic against the actually stored minute rows, judged at
each real audit instant (as-of). Never writes account state, orders or history.
Terminal states are absorbed at the first audit round at/after the 11:30
window close (11:25 is refresh/snapshot only, never a pre-close freeze).
"""
import argparse
import asyncio
import json
from collections import Counter
from datetime import datetime

from sqlalchemy import text

from app.database import engine
from app.services import dynamic_entry, minute_bars
from app.services.data_evidence import SH, quote_time
from app.services.paper_account import attach_fallback_volumes

DAY = '2026-12-11'
# The morning entry window closes at 11:30 (owner ruling 2026-12-12: 11:25 is
# refresh/snapshot only). A terminal verdict absorbed by the first later audit
# round still belongs to the close instant, never to that afternoon round.
WINDOW_CLOSE = DAY + 'T11:30:00+08:00'


async def main(out_path):
    async with engine.connect() as c:
        candidates = [dict(s) for s in (await c.execute(text(
            "SELECT id,code,name,strategy,trade_date,created_at,evidence FROM wb_paper_signals "
            "WHERE trade_date=:d AND strategy='morning_dynamic_v2' ORDER BY id"), {'d': DAY})).mappings()]
        audits = (await c.execute(text(
            "SELECT id,payload FROM wb_sim_audit WHERE day=:d "
            "AND payload->>'asof' < '2026-12-11T13:01' ORDER BY id"), {'d': DAY})).mappings().all()
        # Real stored calendar: the fallback needs the prior five sessions,
        # a single-day list silently disabled all historical volume reads.
        from app.services.market_session import stored_calendar
        calendar = await stored_calendar()
        if DAY not in calendar:
            calendar = sorted(set(calendar) | {DAY})
        codes = list(dict.fromkeys(s['code'] for s in candidates))
        results = []
        for s in candidates:
            created = quote_time(s['created_at'])
            rounds = [a for a in audits if quote_time(a['payload']['asof']) >= created]
            final = None
            trail = []
            expired_missing = None
            for a in rounds:
                now = quote_time(a['payload']['asof'])
                # Recorded decision for this candidate in that round, if any.
                rec = next((d for d in a['payload'].get('decisions', [])
                            if d.get('signal_id') == s['id']), None)
                if rec and rec.get('state') in ('bought', 'processed'):
                    final = dict(state=rec['state'], issue='processed', reason=rec['reason'],
                                 at=now.isoformat(), audit_id=a['id'], source='recorded')
                    trail.append(dict(audit_id=a['id'], at=now.isoformat(), state=rec['state'], reason=rec['reason']))
                    break
                # Terminal absorption: once expired (10:00 no-data or the
                # 11:30 window close), every later round replays the frozen
                # verdict verbatim BEFORE any gate recomputation. No fresh
                # data can flip it back to waiting/confirmed, and the recorded
                # gap minutes stay the ones known at the terminal instant.
                if final and final.get('state') in ('expired', 'confirmed') and final.get('terminal_at'):
                    # The 11:30 close absorbs confirmed too: later rounds replay
                    # it verbatim, afternoon data can never flip the morning.
                    if final['state'] == 'confirmed':
                        trail.append(dict(audit_id=a['id'], at=now.isoformat(), state='confirmed',
                                          issue=final['issue'], reason=final['reason'],
                                          terminal_at=final['terminal_at'],
                                          missing_bars=final.get('missing_bars', []),
                                          borrowed_bucket=final.get('borrowed_bucket')))
                        continue
                    trail.append(dict(audit_id=a['id'], at=now.isoformat(), state='expired',
                                      issue=final['issue'], reason=final['reason'],
                                      terminal_at=final['terminal_at'],
                                      missing_bars=final.get('missing_bars', []),
                                      borrowed_bucket=final.get('borrowed_bucket')))
                    continue
                if expired_missing:
                    final = dict(state='expired', issue=expired_missing['issue'],
                                 reason=expired_missing['reason'], at=now.isoformat(),
                                 audit_id=a['id'], source='replay',
                                 terminal_at=expired_missing['terminal_at'],
                                 missing_bars=expired_missing.get('missing_bars', []))
                    trail.append(dict(audit_id=a['id'], at=now.isoformat(), state='expired',
                                      issue=final['issue'], reason=final['reason'],
                                      terminal_at=final['terminal_at'],
                                      missing_bars=final.get('missing_bars', [])))
                    continue
                hm = now.strftime('%H:%M')
                one, snapshot = await minute_bars.minute_sets([s['code']], DAY, now)
                rows = await minute_bars.execution_bars5_many([s['code']], DAY, now, snapshot=snapshot)
                packet = {'minutes': rows[s['code']], 'minutes1': one.get(s['code'], [])}
                await attach_fallback_volumes(c, [s], {s['code']: packet}, DAY, now, calendar)
                gate = dynamic_entry.signal(packet['minutes'], now,
                                            s['evidence'].get('opening_eligible', False),
                                            minutes1=packet['minutes1'],
                                            fallback_days=packet.get('fallback_days'))
                if hm >= '10:00' and gate['level'] == 'none' and gate['issue'] == 'missing_bars' \
                        and not dynamic_entry.completed_bars(packet['minutes'], now):
                    from app.services.minute_diagnostics import window_gaps
                    gaps = gate.get('missing_bars') or window_gaps(packet['minutes'], now)
                    detail = ('缺 ' + ','.join(gaps) + ' 采样分钟') if gaps else '无有效完整5分钟采样'
                    reason = f'截至10:00仍无可判数据（{detail}），当日终止观察'
                    expired_missing = dict(reason=reason, issue='missing_bars',
                                           terminal_at=now.isoformat(), missing_bars=gaps)
                    final = dict(state='expired', issue='missing_bars', reason=reason,
                                 at=now.isoformat(), audit_id=a['id'], source='replay',
                                 terminal_at=now.isoformat(), missing_bars=gaps)
                elif hm >= '11:30':
                    # Window close (owner ruling 2026-12-12): 11:25 is only a
                    # refresh/snapshot. The first round at/after 11:30 absorbs
                    # the actual terminal verdict from the last pre-close
                    # evaluation (same as paper_account.advance): a candidate
                    # confirmed before the close stays confirmed (a missed buy
                    # is never rewritten after the fact); the rest expire with
                    # their real pre-close reason. signal() itself returns
                    # 'window' after 11:30, which is not a shape verdict.
                    if final and final.get('state') == 'confirmed':
                        final = dict(final, terminal_at=WINDOW_CLOSE, absorbed_at=now.isoformat(),
                                     audit_id=a['id'], window_closed=True)
                    else:
                        reason = (final or {}).get('reason') or '早盘入场窗口结束'
                        issue = (final or {}).get('issue') or 'not_strong'
                        final = dict(state='expired', issue=issue, reason=reason,
                                     at=now.isoformat(), audit_id=a['id'], source='replay',
                                     terminal_at=WINDOW_CLOSE, absorbed_at=now.isoformat(),
                                     missing_bars=(final or {}).get('missing_bars', []),
                                     borrowed_bucket=(final or {}).get('borrowed_bucket'),
                                     volume_evidence=(final or {}).get('volume_evidence'))
                else:
                    final = dict(state=gate['state'], issue=gate.get('issue'), reason=gate['reason'],
                                 at=now.isoformat(), audit_id=a['id'], source='replay',
                                 setup=gate.get('setup'), bar=gate.get('bar', {}).get('t') if gate.get('bar') else None,
                                 missing_bars=gate.get('missing_bars', []),
                                 borrowed_bucket=gate.get('borrowed_bucket'),
                                 volume_evidence=gate.get('volume_evidence'))
                trail.append(dict(audit_id=a['id'], at=now.isoformat(), state=final['state'],
                                  issue=final['issue'], reason=final['reason'],
                                  terminal_at=final.get('terminal_at'),
                                  missing_bars=final.get('missing_bars', []),
                                  borrowed_bucket=final.get('borrowed_bucket')))
            results.append(dict(signal_id=s['id'], code=s['code'], name=s['name'],
                                created_at=s['created_at'].isoformat(),
                                opening_eligible=s['evidence'].get('opening_eligible', False),
                                rounds=len(rounds), terminal=final, trail=trail))
    # PIT guard: a morning verdict may never carry an afternoon timestamp.
    late = [r['code'] for r in results
            if ((r['terminal'] or {}).get('terminal_at') or '') > WINDOW_CLOSE]
    if late:
        raise RuntimeError(f'终态时间戳晚于11:30收盘：{late}')
    summary = Counter((r['terminal'] or {}).get('state') for r in results)
    issues = Counter((r['terminal'] or {}).get('issue') for r in results)
    report = dict(day=DAY, strategy='morning_dynamic_v2', candidates=len(results),
                  terminal_states=dict(summary), terminal_issues=dict(issues),
                  waiting=sum(1 for r in results if (r['terminal'] or {}).get('state') == 'waiting'),
                  note='只读回放：真实审计时点 as-of + 修复后门禁；不写账户、不造成交。',
                  results=results)
    with open(out_path, 'w') as f:
        json.dump(report, f, ensure_ascii=False, indent=1, default=str)
    print('candidates:', len(results))
    print('terminal_states:', dict(summary))
    print('terminal_issues:', dict(issues))
    print('waiting:', report['waiting'])
    await engine.dispose()


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--out', required=True)
    args = p.parse_args()
    asyncio.run(main(args.out))