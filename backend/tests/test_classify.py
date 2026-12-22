"""Display-only industry fallback, receipt dates and safe daily publication."""
from datetime import datetime
from pathlib import Path

import pytest

from app.adapters import fuyao
from app.services import classify as c

DAY = "2026-12-18"
AT = datetime(2026, 12, 19, 12, tzinfo=c.SH)
MEMBER = dict(industry="种植业与林业", industry_code="881101", industry_asof="2026-06-26")
OFFICIAL = dict(board="汽车零部件", board_code="881126", src="fuyao",
                fetched_at=AT.isoformat(), evidence=fuyao.PATH)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GUANMAI_CLASSIFY_ROOT", str(tmp_path / "derived"))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))


def packet(rows, day=DAY):
    return dict(status="ready", payload=rows, trade_date=day, fetched_at=day + "T15:00:00+08:00")


def test_official_reference_precedes_legacy_but_never_backdates():
    out = c.resolve("920097", local=MEMBER, override=OFFICIAL)
    assert (out["board"], out["board_src"], out["board_code"]) == ("汽车零部件", "fuyao", "881126")
    assert out["board_as_of"] == AT.isoformat() and out["reference_only"]


def test_human_override_must_have_source_and_receipt():
    assert c.resolve("920097", override=dict(board="X"), local=MEMBER)["board_src"] == "ths_local"
    out = c.resolve("920097", override=dict(OFFICIAL, src="manual", evidence="research-1"), local=MEMBER)
    assert out["board_src"] == "override"


def test_local_before_stockpool():
    assert c.resolve("000001", local=MEMBER, pool={"hy":"X"})["board_src"] == "ths_local"


def test_pool_before_industry2():
    r = c.resolve("000001", pool={"hy":"Y"}, youzi={"industry2":"Z"})
    assert r["board"] == "Y" and r["board_src"] == "pool_evidence"
    assert r["fallback_chain"] == ["override", "ths_local", "pool_evidence"]


def test_industry1_never_silently_buckets():
    r = c.resolve("000001", youzi={"industry1":"X", "industry2":"Z"})
    assert r["board"] == "Z" and r["board_src"] == "youzi"
    assert c.resolve("000001", youzi={"industry1":"X"})["board_src"] == "unclassified"


def test_fit_is_labeled_and_requires_explicit_evidence():
    r = c.resolve("000001", local_fit=OFFICIAL)
    assert r["board_src"] == "local_fit" and r["reference_only"]
    assert c.resolve("000001", local_fit={"board":"X", "pct":9})["board"] == "未分类"


def test_bj_separate_bucket_requires_explicit_noncoverage():
    assert c.resolve("920097")["board_src"] == "unclassified"
    assert c.resolve("920097", bj_uncovered=True)["board_src"] == "exchange_rule"
    r = c.resolve("920097", bj_uncovered=True, override=OFFICIAL)
    assert r["board_src"] == "fuyao"


def test_wrong_day_never_replaces_membership():
    ev = dict(basic_stock_list=packet([{"dm":"920097.BJ"}]),
              stockpool_limit_up=packet([{"dm":"920097", "hy":"Y"}], "2026-12-17"),
              stockpool_strong=packet([{"dm":"920097", "hy":"Z", "t":"2026-12-17 15:30:00"}]),
              youzi_auction_snapshot=packet({"rows":[{"code":"920097", "uptime":"2026-12-17 09:25:00",
                                                       "industry2":"X"}]}))
    d = c.publish_day(DAY, ev)
    assert d["counts"] == {"unclassified":1}
    assert d["unclassified"][0]["code"] == "920097"
    assert c.load_day("2026-12-17") is None


def test_auction_only_stock_does_not_mutate_screen_and_reports_provenance():
    c._write(c.root() / "classify_overrides.json", {"stocks":{"920097":OFFICIAL}})
    ev = dict(basic_stock_list=packet([{"dm":"000001.SZ"}]),
              stockpool_strong=packet([{"dm":"000001", "hy":"汽车零部件"}]),
              youzi_auction_snapshot=packet({"rows":[{"code":"920097", "industry1":"X"}]}))
    d = c.publish_day(DAY, ev)
    assert d["universe"] == dict(basic=1, auction=1, union=2)
    assert d["groups"][0]["source_counts"] == {"fuyao":1, "pool_evidence":1}
    origin = [{"code":"920097","industry":"Z","score":77}]
    r = c.annotate(origin, DAY)[0]
    assert r["board_src"] == "fuyao" and r["industry"] == "Z" and r["score"] == 77
    assert "board_src" not in origin[0]


def test_eod_immutable_and_current_day_can_grow(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return datetime(2026,12,18,11,tzinfo=c.SH)
    monkeypatch.setattr(c, "datetime", Clock)
    ev = dict(basic_stock_list=packet([{"dm":"000001.SZ"}]))
    assert not c.publish_day(DAY, ev)["closed"]
    ev["basic_stock_list"]["payload"].append({"dm":"600519.SH"})
    assert c.publish_day(DAY, ev)["universe"]["union"] == 2
    assert c.publish_day(DAY, {})["universe"]["union"] == 2
    monkeypatch.setattr(Clock, "now", lambda tz: AT)
    assert c.publish_day(DAY, ev)["closed"]
    ev["basic_stock_list"]["payload"].append({"dm":"920097.BJ"})
    assert c.publish_day(DAY, ev)["universe"]["union"] == 2


def test_empty_day_never_becomes_immutable_and_read_is_local():
    assert c.publish_day(DAY, {})["status"] == "missing"
    assert c.load_day(DAY) is None
    assert c.load_day("../../secret") is None
    assert c.annotate([{"code":"000001","industry2":"X"}],DAY)[0]["board"]=="X"


def test_crosscheck_only_lists_disagreements():
    ev = dict(sector_csrc_industry=packet([dict(dm="A",mc="X"), dict(dm="A",mc="Y")]))
    r = c.crosscheck(DAY, ev, dict(industries=[dict(name="X")]))
    assert r["checks"]["sector_csrc_industry"]["id_conflicts"] == {"A":["X","Y"]}
    assert r["checks"]["sector_concept_list"]["status"] == "missing"
    assert not c.publish_day(DAY, ev)["stocks"]


def test_refresh_keeps_manual_and_guards_bad_legacy(monkeypatch):
    import refresh_classification as worker
    c._write(c.root() / "classify_overrides.json", {"stocks":{"920097":dict(OFFICIAL, src="manual")}})
    monkeypatch.setattr(fuyao, "lookup", lambda codes:pytest.fail("network"))
    assert worker.sync_reference(["920097"],AT,allow_fetch=True)["status"] == "covered"
    assert worker.sync_reference([str(i) for i in range(101)],AT,allow_fetch=True)["calls"] == 0
    assert worker.sync_reference(["600519"],AT,allow_fetch=False)["status"] == "local"
    assert c.overrides()["stocks"]["920097"]["src"] == "manual"


def test_partial_replay_rejected_before_publication():
    import refresh_classification as worker
    with pytest.raises(ValueError):
        worker.sync_reference(["920097","600519"],AT,receipt={"stocks":{"920097":OFFICIAL},"gaps":{}})
    assert not c.overrides()["stocks"]


def test_wrong_date_file_is_ignored():
    p = c.root() / "classify" / f"{DAY}.json"
    c._write(p, {"day":"2026-12-17","stocks":{"920097":OFFICIAL}})
    assert c.load_day(DAY) is None
    p.write_text("{")
    assert c.load_day(DAY) is None


def test_auction_uses_classified_copies_and_independent_clocks():
    from app.youzi.service import _auction_view
    c._write(c.root() / "classify_overrides.json", {"stocks":{"920097":OFFICIAL}})
    raw=[dict(code="920097",name="N泓毅",industry1="旧口径", industry2="", price=10,pct=12.01,
              amount=100,uptime=DAY+" 09:25:30")]
    v = _auction_view(raw, DAY, AT)
    assert v["as_of"].startswith(DAY+"T09:25") and v["src_chain"] == ["youzi","fuyao"]
    assert v["summary"]["industry_as_of"] == AT.isoformat()
    assert v["summary"]["industries"][0]["source_counts"] == {"fuyao":1}
    assert v["summary"]["top_change"][0]["board"] == "汽车零部件"
    assert "board" not in raw[0]
    assert _auction_view(raw, "2026-12-17")["status"] == "missing"
