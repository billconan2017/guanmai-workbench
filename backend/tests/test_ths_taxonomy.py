"""THS taxonomy snapshot: loader, membership fallback, screen integration."""
import json

import pytest

from app.services import ths_taxonomy
from app.services.enrichment import membership


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    data = {
        "generated_at": "2026-12-15T00:00:00+00:00",
        "source": {"db": "guanmai_reference", "members_asof": "2026-06-26", "named_stocks": 2,
                   "note": "881二级有成员，884三级仅目录"},
        "stocks": {
            "600519": {"code": "600519", "industry_code": "881273", "industry": "白酒",
                       "industry_source": "ths_member", "industry_asof": "2026-06-26",
                       "concepts": ["白酒概念", "超级品牌"]},
            "002594": {"code": "002594", "industry_code": "881125", "industry": "汽车整车",
                       "industry_source": "ths_industry_member", "industry_asof": "2026-06-26",
                       "concepts": []},
        },
        "industries": [{"code": "881273", "name": "白酒", "count": 1,
                        "children": [{"code": "884xxx", "name": "白酒Ⅲ"}]},
                       {"code": "881125", "name": "汽车整车", "count": 1, "children": []}],
        "detail_catalog": [],
    }
    path = tmp_path / "ths_taxonomy.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("THS_TAXONOMY_PATH", str(path))
    ths_taxonomy.reset()
    yield path, data
    ths_taxonomy.reset()


def test_loader_classifies_and_reports_vintage(snapshot):
    path, data = snapshot
    ref = ths_taxonomy.classify("600519")
    assert ref["industry"] == "白酒" and ref["industry_code"] == "881273"
    assert ths_taxonomy.classify("999999") is None
    assert "2026-06-26" in ths_taxonomy.source_note()
    assert ths_taxonomy.industries()[0]["name"] == "白酒"


def test_loader_reloads_on_mtime_and_degrades_on_missing(snapshot, monkeypatch):
    path, data = snapshot
    assert ths_taxonomy.classify("600519")["industry"] == "白酒"
    data["stocks"]["600519"]["industry"] = "黄酒"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    import os
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert ths_taxonomy.classify("600519")["industry"] == "黄酒"
    monkeypatch.setenv("THS_TAXONOMY_PATH", str(path.with_name("absent.json")))
    ths_taxonomy.reset()
    assert ths_taxonomy.classify("600519") is None
    assert ths_taxonomy.industries() == [] and ths_taxonomy.source_note() is None


def test_loader_survives_torn_json(snapshot):
    path, _ = snapshot
    path.write_text("{torn", encoding="utf-8")
    ths_taxonomy.reset()
    assert ths_taxonomy.classify("600519") is None


def test_membership_falls_back_to_ths_and_merges_concepts(snapshot):
    r = membership({}, "600519")
    assert r["industry"] == "白酒" and r["industry_code"] == "881273"
    assert r["api"] == "ths_taxonomy" and r["concepts"] == ["白酒概念", "超级品牌"]
    assert "2026-06-26" in r["note"]


def test_membership_vendor_industry_wins_but_ths_still_visible(snapshot):
    ev = {"sector_of_stock:600519": {"status": "ready", "fetched_at": "2026-12-15T10:00:00+08:00",
                                     "payload": [{"code": "sw2_1", "name": "A股-申万二级-白酒Ⅱ"},
                                                 {"code": "chgn_9", "name": "A股-热门概念-酿酒"}]}}
    r = membership(ev, "600519")
    assert r["industry"] == "白酒Ⅱ" and r["api"] == "sector_of_stock"
    assert r["ths_industry"] == "白酒"
    assert r["concepts"] == ["酿酒", "白酒概念", "超级品牌"]


def test_membership_unknown_stock_stays_none(snapshot):
    r = membership({}, "999999")
    assert r["industry"] is None and r["concepts"] == []


def test_screen_rows_use_ths_when_pool_and_vendor_silent(snapshot, monkeypatch):
    from app.services import workbench as wb
    monkeypatch.setattr(wb, "screen_health", lambda ev: [])
    ev = {
        "basic_stock_list": {"status": "ready", "payload": [{"dm": "600519", "mc": "贵州茅台"}, {"dm": "002594", "mc": "比亚迪"}]},
        "market_snapshot_all": {"status": "ready", "payload": [
            {"dm": "600519", "mc": "贵州茅台", "p": 1500, "pc": 1.2, "cje": 5e8, "t": "2026-12-14 15:00:00"},
            {"dm": "002594", "mc": "比亚迪", "p": 300, "pc": 2.0, "cje": 9e8, "t": "2026-12-14 15:00:00"}]},
        "basic_trade_calendar": {"status": "ready", "payload": ["2026-12-14"]},
    }
    report, universe = wb._score_screen("2026-12-14", "review", "short", ev, ev, [], None,
                                        ["2026-12-14"], None)
    rows = {r["code"]: r for r in report["rows"]}
    assert rows["600519"]["industry"] == "白酒"
    assert rows["600519"]["industry_code"] == "881273"
    assert rows["600519"]["industry_source"] == "ths_member"
    assert rows["002594"]["industry"] == "汽车整车"
    taxonomy = report["industry_taxonomy"]
    assert {t["name"] for t in taxonomy} == {"白酒", "汽车整车"}
    assert report["industry_taxonomy_note"] and "2026-06-26" in report["industry_taxonomy_note"]


def test_screen_pool_industry_wins_over_reference(snapshot, monkeypatch):
    from app.services import workbench as wb
    monkeypatch.setattr(wb, "screen_health", lambda ev: [])
    ev = {
        "basic_stock_list": {"status": "ready", "payload": [{"dm": "600519", "mc": "贵州茅台"}]},
        "market_snapshot_all": {"status": "ready", "payload": [
            {"dm": "600519", "mc": "贵州茅台", "p": 1500, "pc": 10, "cje": 5e8, "t": "2026-12-14 15:00:00"}]},
        "stockpool_limit_up": {"status": "ready", "payload": [{"dm": "600519", "hy": "当日池行业", "Lbc": 1}]},
        "basic_trade_calendar": {"status": "ready", "payload": ["2026-12-14"]},
    }
    report, _ = wb._score_screen("2026-12-14", "review", "short", ev, ev, [], None,
                                 ["2026-12-14"], None)
    row = report["rows"][0]
    assert row["industry"] == "当日池行业" and row["industry_source"] == "stockpool"
    assert row["industry_code"] is None  # pool label is not a THS board code
