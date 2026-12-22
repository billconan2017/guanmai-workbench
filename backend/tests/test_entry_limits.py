"""Point-in-time receipt tests. No network, accounts or production files."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock
import pytest
from app.services import (
    disclosure_guard,
    entry_limits as band,
    fuyao_panels,
    live_inputs,
    workbench,
)
from app.youzi.client import youzi

DAY = "2026-12-22"
CODE = "600658"
NOW = datetime.fromisoformat(DAY + "T10:34:46+08:00")
IDENTITY = dict(listing="1993-05-24", name="电子城")
QUOTE = dict(
    dm=CODE,
    code=CODE,
    t=DAY + " 10:34:31",
    v=724735,
    p=3.99,
    pc=-9.7285,
    yc=4.42,
    o=4.33,
    h=4.33,
    l=3.98,
)
BOOK = {
    "代码": CODE,
    "昨收": 4.42,
    "今开": 4.33,
    "最高": 4.33,
    "最新": 3.99,
    "最低": 3.98,
    "涨停": 4.86,
    "跌停": 3.98,
}
THS = dict(
    source="fuyao",
    day=DAY,
    status="ready",
    kind="auction",
    provider_at=DAY + " 09:26:04",
    received_at=DAY + " 09:26:05",
    items=[
        dict(code=CODE, thscode=CODE + ".SH", pre_close_price=4.42, open_price=4.33)
    ],
)
INS = dict(
    ii=CODE + ".SH",
    name=IDENTITY["name"],
    pc=4.24,
    up=4.66,
    dp=3.82,
    pk=0.01,
    od="19930524",
    **{"is": 0},
)


def proof(**kw):
    defaults = dict(
        code=CODE,
        day=DAY,
        identity=IDENTITY,
        quote=QUOTE,
        book=[BOOK],
        panel=THS,
        requested=NOW - timedelta(seconds=4),
        received=NOW,
        now=NOW,
    )
    return band.crosscheck(**{**defaults, **kw})


def test_book_is_evidence_not_a_quote_or_a_retroactive_permit():
    one = proof()[0]
    assert (one["h"], one["l"], one["base"], one["opening"]) == (4.86, 3.98, 4.42, 4.33)
    assert one["book_source_at"] is None and one["fuyao_auction"]["base"] == 4.42
    assert band.usable(one, CODE, DAY, NOW, QUOTE)
    assert not band.usable(one, CODE, DAY, NOW - timedelta(seconds=1), QUOTE)
    assert not band.usable(one, CODE, DAY, NOW + timedelta(minutes=5), QUOTE)
    assert not band.usable(one, CODE, DAY, NOW, dict(QUOTE, dm="600198"))
    for k, v in dict(
        h=4.85,
        l=3.97,
        base=4.24,
        exit_only=True,
        execution_eligible=False,
        book_received_at=None,
    ).items():
        assert not band.usable({**one, k: v}, CODE, DAY, NOW, QUOTE)


@pytest.mark.parametrize(
    "args",
    [
        dict(book=[]),
        dict(book=[BOOK, BOOK]),
        dict(book=[dict(BOOK, 代码="600198")]),
        dict(book=[dict(BOOK, 日期="20261221")]),
        dict(book=[dict(BOOK, 今开=4.32)]),
        dict(book=[dict(BOOK, 涨停=4.33)]),
        dict(book=[dict(BOOK, 跌停=3.97)]),
        dict(book=[dict(BOOK, 昨收=4.24)]),
        dict(book=[dict(BOOK, 最新=3.92)]),
        dict(quote=dict(QUOTE, src="youzi")),
        dict(quote=dict(QUOTE, quote_source="market_snapshot_all")),
        dict(quote=dict(QUOTE, sf=1)),
        dict(quote=dict(QUOTE, t=DAY + " 10:30:00")),
        dict(quote=dict(QUOTE, t=DAY + " 10:35:00")),
        dict(identity=dict(IDENTITY, name="ST样本")),
        dict(panel=dict(THS, received_at=DAY + " 10:42:00")),
        dict(panel=dict(THS, items=[dict(THS["items"][0], open_price=4.26)])),
        dict(panel=dict(status="missing", reason="invalid_snapshot")),
        dict(requested=NOW - timedelta(seconds=16)),
    ],
)
def test_conflicts_are_not_filled_with_formula_prices(args):
    assert not proof(**args)


@pytest.fixture
def vendors(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    ev = {
        "basic_trade_calendar": dict(
            payload=["2026-12-" + str(i) for i in (15, 16, 17, 18, 21, 22)]
        ),
        "basic_stock_list": dict(
            status="ready",
            fetched_at=NOW.isoformat(),
            payload=[dict(dm=CODE, mc=IDENTITY["name"])],
        ),
    }
    warning = dict(status="ready", items=[])
    monkeypatch.setattr(band, "datetime", Clock)
    monkeypatch.setattr(band, "_bands", {})
    monkeypatch.setattr(disclosure_guard, "screening", lambda *_: warning)
    monkeypatch.setattr(workbench, "evidence", AsyncMock(return_value=ev))
    monkeypatch.setattr(workbench, "save_evidence", AsyncMock())
    calls = {
        "kline_stop_price_history": [],
        "basic_stock_instrument": INS,
        "market_quote_multi": [QUOTE],
    }

    async def lm(api, *a, **kw):
        return dict(ok=True, data=calls[api])

    monkeypatch.setattr(workbench.liangmai, "call", lm)
    monkeypatch.setattr(fuyao_panels, "read", lambda *_: THS)
    monkeypatch.setattr(youzi, "configured", lambda: True)
    book = AsyncMock(
        return_value=dict(ok=True, code=0, data=[BOOK], _meta={"httpStatus": 200})
    )
    monkeypatch.setattr(youzi, "call", book)
    return calls, book, warning, ev


async def test_missing_lm_stale_instrument_real_route_and_fresh_warning(vendors):
    calls, book, warning, ev = vendors
    for i in range(2):
        records = await live_inputs.limits(CODE, DAY, NOW, QUOTE)
        assert records[0]["source"] == band.SOURCE
        assert workbench.save_evidence.await_args.args[2]["data"] == records
    assert book.await_count == 1
    warning["items"] = [dict(code=CODE, reason="停牌")]
    assert not await live_inputs.limits(CODE, DAY, NOW, QUOTE)
    assert book.await_count == 1


async def test_upstream_price_takes_precedence_and_conflicts_are_vetoed(vendors):
    calls, book, _, ev = vendors
    price = dict(t=DAY, h=4.86, l=3.98)
    calls["kline_stop_price_history"] = [price]
    assert await live_inputs.limits(CODE, DAY, NOW, QUOTE) == [price]
    calls["kline_stop_price_history"] = [price, dict(price, h=4.85)]
    assert not await live_inputs.limits(CODE, DAY, NOW, QUOTE)
    calls["kline_stop_price_history"] = []
    ev["stockpool_strong"] = dict(
        status="ready", fetched_at=NOW.isoformat(), payload=[dict(code=CODE, ztp=4.66)]
    )
    assert not await live_inputs.limits(CODE, DAY, NOW, QUOTE)
    assert book.await_count == 0


async def test_no_exit_replay_or_unverified_source_reuse(vendors, monkeypatch):
    calls, book, warning, ev = vendors
    monkeypatch.setattr(live_inputs, "public_limit_quote", AsyncMock(return_value=""))
    assert not await live_inputs.limits(CODE, DAY, NOW, QUOTE, held_fallback=True)
    assert not await live_inputs.limits(CODE, DAY, NOW)
    warning["status"] = "missing"
    assert not await live_inputs.limits(CODE, DAY, NOW, QUOTE)
    assert book.await_count == 0
    warning["status"] = "ready"
    book.side_effect = TimeoutError()
    assert not await live_inputs.limits(CODE, DAY, NOW, QUOTE)
    assert book.await_count == 1
