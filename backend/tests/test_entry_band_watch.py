"""No production file, account, DB or vendor access."""

import json
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import entry_band_watch as watch

C = "600658"
DAY = "2026-12-22"
NOW = datetime.fromisoformat(DAY + "T09:36:00+08:00")
NAMES = {C: "电子城"}
DAYS = ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", DAY]
BOOK = {
    "代码": C,
    "最新": 3.99,
    "最高": 4.33,
    "最低": 3.98,
    "今开": 4.33,
    "昨收": 4.42,
    "涨停": 4.86,
    "跌停": 3.98,
}
Q = {
    "dm": C,
    "t": (NOW - timedelta(seconds=10)).isoformat(),
    "v": 1234,
    "p": 3.99,
    "pc": -9.7285,
    "yc": 4.42,
    "o": 4.33,
    "h": 4.33,
    "l": 3.98,
}
INSTRUMENT = {
    "ii": C,
    "ei": "SH",
    "name": "电子城",
    "od": "1993-05-24",
    "pk": 0.01,
    "is": 0,
    "pc": 4.24,
    "up": 4.66,
    "dp": 3.82,
}


@pytest.fixture
def live(tmp_path, monkeypatch):
    s = SimpleNamespace(
        at=NOW,
        root=tmp_path,
        folder=tmp_path / "bands" / DAY,
        calls=[],
        deny=False,
        ev={
            "basic_trade_calendar": {"payload": DAYS, "status": "ready"},
            "basic_stock_list": {
                "payload": [{"dm": C, "mc": "电子城"}],
                "fetched_at": NOW - timedelta(minutes=20),
                "status": "ready",
            },
        },
        warnings={"status": "ready", "items": [], "asof": NOW.isoformat()},
        quote=dict(Q),
        book=dict(BOOK),
        base=4.42,
        panel={},
    )

    class Client:
        settings = MagicMock()

        async def connect(self):
            pass

        async def close(self):
            pass

        async def call(self, api, params, **kw):
            s.calls.append((api, params))
            assert kw["ttl"] == 0
            if api == "basic_stock_instrument":
                return {"ok": True, "data": dict(INSTRUMENT, ii=params["full_code"])}
            if api == "market_quote_multi":
                return {"ok": True, "data": [s.quote]}
            assert api == watch.BID_ASK_PATH and kw["method"] == "POST"
            if s.deny:
                raise TimeoutError("do not expose provider messages")
            return {"ok": True, "code": 0, "_meta": {"httpStatus": 200}, "data": [s.book]}

    def snapshot(codes, day):
        s.calls.append(("snapshot", codes))
        return {
            c: {
                "source": "fuyao",
                "base": s.base,
                "opening": 4.33,
                "code": c,
                "day": day,
                "status": "ready",
                "received_at": s.at.isoformat(),
                "batch_at": s.at.isoformat(),
                "source_at": None,
            }
            for c in codes
        }

    monkeypatch.setattr(watch, "_now", lambda: s.at)
    monkeypatch.setattr(watch, "_evidence", lambda *_: s.ev)
    monkeypatch.setattr(watch.fuyao_panels, "read", lambda *_: s.panel)
    monkeypatch.setattr(watch.guard, "screening", lambda *_: s.warnings)
    monkeypatch.setattr(watch, "LiangmaiClient", Client)
    monkeypatch.setattr(watch, "YouziClient", Client)
    monkeypatch.setattr(watch, "_snapshot", snapshot)
    s.run = lambda codes=NAMES: watch.refresh(codes, s.at, tmp_path)
    s.row = lambda: json.loads((s.folder / (C + ".json")).read_text())
    return s


def test_preopen_no_permit_and_morning_uses_prepared_identity(live):
    live.at = NOW.replace(minute=18)
    assert live.run()["ready"] == 0 and live.row()["proof"] is None
    assert [a for a, _ in live.calls] == ["basic_stock_instrument"]
    live.at = NOW
    assert live.run()["ready"] == 1
    assert [a for a, _ in live.calls] == [
        "basic_stock_instrument",
        "snapshot",
        "market_quote_multi",
        watch.BID_ASK_PATH,
    ]
    row = live.row()
    assert row["ths"]["source"] == "fuyao" and row["ths"]["source_at"] is None
    assert row["proof"]["book_source_at"] is None
    assert row["proof"]["requested_at"] == row["book_requested"]
    assert row["proof"]["book_received_at"] == row["book_received"]
    assert row["proof"]["h"] == 4.86 and row["instrument"]["up"] == 4.66
    assert watch.entry_limits.usable(row["proof"], C, DAY, NOW, row["quote"])
    assert not watch.entry_limits.usable(row["proof"], C, DAY, NOW + timedelta(minutes=4), row["quote"])
    live.at += timedelta(minutes=6)
    assert live.run()["ready"] == 1 and len(live.calls) == 4
    live.ev["stockpool_strong"] = {
        "payload": [{"dm": C, "ztp": 4.88}],
        "status": "ready",
        "fetched_at": live.at,
    }
    assert live.run()["conflict"] == 1 and live.row()["proof"] is None
    assert json.loads((live.folder / ".history.jsonl").read_text())["proof"] == row["proof"]


def test_disclosure_and_other_boards_do_not_consume_slots(live):
    live.warnings["items"] = [{"code": C, "reason": "停牌"}]
    assert live.run({**NAMES, "300001": "示例", "600001": "*ST示例", "../../": "坏路径"})["blocked"] == 3
    assert not live.calls
    assert not live.row()["proof"]


def test_missing_disclosures_never_seal(live):
    live.warnings["status"] = "missing"
    assert not live.run()["ready"] and not live.row()["proof"]


@pytest.mark.parametrize("change", ["late_quote", "base", "band", "wrong_day", "wrong_symbol", "wrong_name"])
def test_non_matching_or_stale_is_not_usable(live, change):
    if change == "late_quote":
        live.quote.update(t=(NOW - timedelta(seconds=121)).isoformat())
    if change == "base":
        live.base = 4.46
    if change == "band":
        live.book["涨停"] = 4.99
    if change == "wrong_day":
        live.book["交易日期"] = "2026-12-21"
    if change == "wrong_symbol":
        live.book["代码"] = "600111"
    if change == "wrong_name":
        live.ev["basic_stock_list"]["payload"][0]["mc"] = "其他"
    assert not live.run()["ready"]
    assert live.row()["proof"] is None


def test_failure_retry_no_false_book(live):
    live.deny = True
    assert live.run()["pending"] == 1
    assert live.row()["reason"] == "book_missing"
    live.deny = False
    live.at += timedelta(seconds=60)
    live.run()
    assert len(live.calls) == 4
    live.at += timedelta(seconds=60)
    live.quote["t"] = live.at.isoformat()
    assert live.run()["ready"] == 1 and len(live.calls) == 6
    assert "provider messages" not in (live.folder / ".history.jsonl").read_text()


def test_preopen_rotation(live):
    live.at = NOW.replace(minute=5)
    codes = {str(600000 + i): "示例" for i in range(15)}
    assert live.run(codes)["instruments"] == 6
    live.run(codes)
    assert len(live.calls) == 6
    live.at += timedelta(seconds=60)
    live.run(codes)
    assert [p["full_code"] for _, p in live.calls] == list(codes)[:12]


def test_missing_calendar_and_late_start(live):
    live.ev["basic_trade_calendar"] = {"payload": DAYS[:-1]}
    assert live.run()["reason"] == "unverified_session"
    live.at = NOW.replace(hour=11, minute=30)
    assert live.run()["reason"] == "outside_window"
    assert watch.refresh(NAMES, NOW, live.root)["reason"] == "outside_window"
    assert not live.calls


def test_no_snapshot_tick_substitution(monkeypatch):
    row = {
        "thscode": C + ".SH",
        "ticker": C,
        "prev_price": 4.42,
        "open_price": 4.33,
        "last_price": 3.99,
        "low_price": 3.98,
        "high_price": 4.33,
        "turnover": 100000,
        "volume": 1000,
        "price_change_ratio_pct": -9.7285,
    }
    data = {"timestamp": int(NOW.timestamp() * 1000), "item": [row]}
    client = MagicMock()
    client.get.side_effect = lambda *a, **k: httpx.Response(200, json={"code": 0, "data": data})
    monkeypatch.setattr(watch, "_now", lambda: NOW)
    monkeypatch.setattr(watch.snapshot, "_open", lambda _: True)
    monkeypatch.setattr(watch.fuyao, "_credential", lambda: "dummy")
    monkeypatch.setattr(watch.fuyao, "quota", lambda _: nullcontext(lambda _: None))
    monkeypatch.setattr(watch.httpx, "Client", lambda **kw: nullcontext(client))
    x = watch._snapshot([C], DAY)[C]
    assert x["source_at"] is None and x["base"] == 4.42
    data["timestamp"] -= 121000
    assert not watch._snapshot([C], DAY)


def test_invalid_identity_and_duplicates_rejected():
    assert not watch._quotes([{**Q, "code": "600111"}])
    assert not watch._quotes([Q, Q])
    assert not watch._unique([BOOK, BOOK], "代码", watch.BOOK)


def test_hard_deadline_even_if_timer_started_on_time(live, monkeypatch):
    fetch = watch._fetch_pair

    async def slow(*args):
        data = await fetch(*args)
        live.at += timedelta(seconds=16)
        return data

    monkeypatch.setattr(watch, "_fetch_pair", slow)
    assert not live.run()["ready"]
    assert live.row()["reason"] == "invalid_receipt_clock"


def test_new_alert_during_request_vetoes(live, monkeypatch):
    fetch = watch._fetch_pair

    async def alerted(*args):
        data = await fetch(*args)
        live.warnings["items"] = [{"code": C, "reason": "停牌"}]
        return data

    monkeypatch.setattr(watch, "_fetch_pair", alerted)
    assert live.run()["blocked"] == 1
    assert not live.row()["proof"]


def test_no_quota_bypass_or_third_party_substitution(live, monkeypatch):
    def limited(*args):
        raise watch.fuyao.ReferenceUnavailable("rate_limited")

    monkeypatch.setattr(watch, "_snapshot", limited)
    assert live.run()["pending"] == 1
    assert live.row()["reason"] == "snapshot_unavailable"
    assert len(live.calls) == 1
    assert live.row()["proof"] is None


def test_preopen_contract_keeps_no_band_on_bad_roster(live):
    live.ev["basic_stock_list"]["status"] = "missing"
    assert live.run()["error"] == "roster_missing"
    assert live.row()["proof"] is None
    assert len(live.calls) == 1


def test_partial_gateway_batch_does_not_discard_other_symbols():
    packet = {
        "ok": False,
        "code": "partial_data",
        "data": [Q],
        "_meta": {
            "api": "market_quote_multi",
            "source": "liangmai",
            "batchErrors": [],
            "missingCodes": ["600111"],
        },
    }
    assert list(watch._batch_quotes(packet)) == [C]
    packet["_meta"]["missingCodes"] = [C]
    assert not watch._batch_quotes(packet)
    packet["_meta"]["missingCodes"] = ["600111"]
    packet["_meta"]["batchErrors"] = ["transport_error"]
    assert not watch._batch_quotes(packet)


def test_real_collector_to_last_local_gate(live,monkeypatch):
    from app.services import entry_preflight as gate
    monkeypatch.setenv("GUANMAI_DISCLOSURE_PATH",str(live.root/"current.json"))
    monkeypatch.setenv("GUANMAI_ENTRY_CHECKS","1")
    assert live.run()["ready"]==1
    row=live.row()
    news=dict(live.warnings,day=DAY)
    issuers=dict(day=DAY,status="partial",asof=NOW.isoformat(),
                 active_codes=[],errors_by_code={"600000":"timeout"},
                 checked_at_by_code={C:NOW.isoformat()})
    def run(scan=issuers,quote=Q,now=NOW):
        return gate.before_buy(C,NAMES[C],DAY,now,news,scan,quote=quote)
    assert run()==(row["proof"],"")
    assert not run(quote=dict(Q,yc=3))[0]
    assert not run(now=NOW+timedelta(minutes=3))[0]
    assert not run(dict(issuers,active_codes=[C]))[0]
    assert not run(dict(issuers,errors_by_code={C:"failed"}))[0]
    assert not run(dict(issuers,checked_at_by_code={C:(NOW-timedelta(minutes=11)).isoformat()}))[0]
    assert not run(dict(issuers,asof=(NOW+timedelta(seconds=1)).isoformat()))[0]
    assert not gate.verified_band(row,C,"其他名称",DAY,NOW)
    assert not gate.verified_band(dict(row,ths=dict(row["ths"],opening=5)),C,NAMES[C],DAY,NOW)
    assert not gate.verified_band(dict(row,proof=dict(row["proof"],h=5)),C,NAMES[C],DAY,NOW)
    assert not gate.verified_band(row,C,NAMES[C],DAY,NOW-timedelta(microseconds=1))
    assert not gate.before_buy(C,NAMES[C],DAY,NOW,news,issuers,signal={"limits":{"h":3}})[0]
    (live.root/"issuer-status.json").write_text(json.dumps(issuers))
    packets={C:{"quote":Q,"limits":[dict(row["proof"])]},"600001":{"limits":[{"exit_only":True}]}}
    def check():
        gate.recheck(packets,[{"code":C,"name":NAMES[C]}],DAY,NOW,news,live.ev)
        return packets[C]["entry_validation"]["issue"]
    assert check()==""
    packets[C]["limits"][0]["exit_only"]=True
    assert "退出" in check()
    assert packets[C]["limits"][0]["exit_only"] and "entry_validation" not in packets["600001"]
    (live.root/"issuer-status.json").write_text("{")
    assert "公告" in check()


def test_dispatch_closed_no_requests_or_receipts(tmp_path, monkeypatch):
    from scripts import entry_watch as scheduler
    monkeypatch.setattr(scheduler,"prepare",lambda *a:({},dict(session="closed")))
    for lane in ("bands","issuer"):
        assert scheduler.run(lane,NOW,tmp_path)["status"]=="closed"
        assert scheduler.run(lane,NOW.replace(hour=23),tmp_path)["status"]=="outside_window"
    assert not list(tmp_path.iterdir())


def test_auction_crosscheck_is_never_a_live_limit(live):
    live.at=NOW.replace(minute=26)
    stamp=live.at.isoformat()
    live.quote["t"]=stamp
    live.panel=dict(source="fuyao",kind="auction",day=DAY,status="partial",received_at=stamp,
                    provider_at=stamp,items=[dict(code=C,thscode=C+".SH",pre_close_price=4.42,open_price=4.33)])
    def preview():
        assert live.run()["ready"]==0 and live.row()["proof"] is None
        row=json.loads((live.folder/".preopen.json").read_bytes())[C]
        assert row["execution_eligible"] is False
        return row["status"]
    assert preview()=="aligned"
    live.at+=timedelta(minutes=2)
    live.book["跌停"]=4.00
    assert preview()=="disagreement"
    live.at=NOW
    live.quote.update(Q)
    assert live.run()["conflict"]==1
    assert sum(a=="market_quote_multi" for a,_ in live.calls)==3
    assert sum(a=="snapshot" for a,_ in live.calls)==1
