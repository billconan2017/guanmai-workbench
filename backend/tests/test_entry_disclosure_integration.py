"""Synthetic entry and exit checks. No service, feed, or account DB required."""
import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import disclosure_guard, dynamic_entry, paper_account

DAY = "2026-12-22"
PRIOR = "2026-12-21"
CODE = "603360"
MARKET = {"allowed": True}


def at(hm, day=DAY):
    return datetime.fromisoformat(f"{day}T{hm}:00+08:00")


def warning(now):
    seen = now.replace(second=0).isoformat()
    return dict(day=now.date().isoformat(), checked_at=now.isoformat(), asof=seen,
                status="ready", items=[dict(code=CODE, name="样本甲", reason="其他风险警示",
                                            detail="实施其他风险警示", id="notice-1",
                                            received_at=seen, available_at=seen)])


@pytest.fixture
def opportunity():
    state = paper_account.initial(at("09:00"))
    state["rules"].update(version=dynamic_entry.VERSION, effective_at=at("09:00").isoformat())
    candidate = dict(id=701, code=CODE, name="样本甲", strategy=dynamic_entry.STRATEGY,
                     trade_date=DAY, created_at=at("09:30"),
                     evidence=dict(previous_date=PRIOR, source_frozen_at=at("17:20", PRIOR).isoformat(),
                                   opening_eligible=False))
    bars = [dict(t=f"{DAY} {hm}:00", o=o, c=c, h=max(o, c)+.02, l=min(o, c)-.02, v=v, sf=0)
            for hm, o, c, v in [("10:45", 10.1, 10.2, 100), ("10:50", 10.2, 10.3, 100),
                                ("10:55", 10.3, 10.2, 100), ("11:00", 10.2, 10.35, 150)]]
    packet = dict(minutes=bars, minutes_observed_at=at("11:01").isoformat(),
                  quote=dict(t=f"{DAY} 11:01:00", p=10.36, yc=10, pc=3.6, v=100, h=10.4, l=10),
                  limits=[dict(t=DAY, h=11, l=9)], sector=dict(allowed=True))
    return state, at("11:01"), [DAY], [candidate], {CODE: packet}, MARKET


@pytest.mark.parametrize("status", ["ready", "partial"])
def test_mid_session_warning_blocks_a_previously_buyable_signal(opportunity, status):
    original, now, *_ = opportunity
    clear = dict(warning(now), status=status, items=[])
    bought, normal = paper_account.advance(*opportunity, disclosure=clear)
    assert normal["buys"] == 1 and bought["orders"][0]["code"] == CODE

    alert = dict(warning(now), status=status)
    blocked, daily = paper_account.advance(*opportunity, disclosure=alert)
    assert daily["buys"] == 0
    for key in ("cash", "positions", "orders"):
        assert blocked[key] == original[key]
    decision = blocked["entry_decisions"]["701"]
    assert decision["state"] == "risk" and decision["entry_stage"] == "disclosure"
    assert decision["signal_issue"] == "disclosure_risk"
    assert decision["disclosure"]["id"] == "notice-1"
    assert decision["disclosure"]["received_at"] == now.isoformat()
    _, closed = paper_account.advance(blocked, at("11:30"), *opportunity[2:], disclosure=clear)
    assert closed["decisions"][0]["state"] == "risk"
    assert closed["decisions"][0]["terminal_at"] == now.isoformat()
    assert closed["decisions"][0]["disclosure"] == decision["disclosure"]


def test_entry_warning_never_blocks_sellable_stop_exit(opportunity):
    holding, daily = paper_account.advance(*opportunity)
    assert daily["buys"] == 1
    tomorrow = "2026-12-23"
    now = at("09:31", tomorrow)
    packet = dict(quote=dict(t=f"{tomorrow} 09:31:00", p=9.8, l=9.75, h=10, yc=10, pc=-2, v=100),
                  limits=[dict(t=tomorrow, h=11, l=9)])
    args = holding, now, [DAY, tomorrow], [], {CODE: packet}, MARKET
    expected, _ = paper_account.advance(*args)
    actual, daily = paper_account.advance(*args, disclosure=warning(now))
    assert daily["sells"] == 1 and daily["positions"] == 0
    assert actual["orders"][-1]["side"] == "sell"
    assert actual == expected


@pytest.mark.asyncio
async def test_morning_registration_rechecks_the_frozen_pool_before_inserting(monkeypatch):
    now = at("09:26")
    batch, auctions = MagicMock(), MagicMock()
    rows = [dict(code=CODE, name="样本甲"), dict(code="600658", name="样本乙")]
    batch.mappings.return_value.first.return_value = dict(payload=dict(rows=rows),
                                                          created_at=at("18:00", PRIOR))
    auctions.mappings.return_value.all.return_value = []
    conn = AsyncMock()
    conn.execute.side_effect = [batch, auctions, None]
    monkeypatch.setattr(disclosure_guard, "screening", lambda day, checked: warning(checked))
    await dynamic_entry.ensure_candidates(conn, now, [PRIOR, DAY])
    inserts = [call.args[1]["c"] for call in conn.execute.await_args_list
               if str(call.args[0]).startswith("INSERT")]
    assert inserts == ["600658"]


@pytest.mark.asyncio
async def test_preopen_freeze_preserves_prior_pool_but_vetoes_both_auction_entries(monkeypatch):
    from app.services import paper_observer as observer

    now = at("09:27")
    rows = [dict(code=CODE, name="样本甲"), dict(code="600658", name="样本乙")]
    prior = dict(rows=rows, hot_codes=[r["code"] for r in rows], rule=observer.VERSION)
    auction = [dict(**r, time=DAY, qczf=3, qccje=1e8, qcwtje=1e8) for r in rows]
    assert len(observer.choose_candidates(auction, DAY, set(prior["hot_codes"]))) == 2
    ev = dict(basic_trade_calendar=dict(payload=[PRIOR, DAY]),
              auction_morning_grab_amount=dict(status="ready", fetched_at=now, payload=auction))
    monkeypatch.setattr(observer.wb, "evidence", AsyncMock(return_value=ev))
    monkeypatch.setattr(disclosure_guard, "screening", lambda day, checked: warning(checked))

    engine = MagicMock()
    monkeypatch.setattr(observer, "engine", engine)
    read = engine.connect.return_value.__aenter__.return_value
    write = engine.begin.return_value.__aenter__.return_value
    exists, previous, inserted = MagicMock(), MagicMock(), MagicMock()
    exists.scalar.return_value = None
    previous.first.return_value = MagicMock(payload=prior, created_at=at("18:00", PRIOR))
    inserted.scalar.return_value = DAY
    read.execute.side_effect = [exists, previous]
    write.execute.return_value = inserted
    result = await observer.freeze(DAY, now)
    assert result == dict(state="frozen", phase="pre", count=2)
    payload = json.loads(write.execute.await_args_list[0].args[1]["v"])
    assert payload["disclosure"]["blocked"][0]["id"] == "notice-1"
    assert {s["strategy"] for s in payload["signals"]} == {"hot_auction_v1", observer.STRATEGY}
    assert {s["row"]["code"] for s in payload["signals"]} == {"600658"}
    excluded = next(r for r in payload["auction_decisions"] if r["code"] == CODE)
    assert excluded["status"] == "excluded" and "公告风险" in excluded["reason"]
    assert prior["hot_codes"] == [CODE, "600658"] and len(prior["rows"]) == 2
