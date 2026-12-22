"""Public notice checks are isolated from production, including the clock."""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import issuer_watch as watch

NOW = datetime.fromisoformat("2026-12-22T08:55:04+08:00")
CODES = {"603578": "三星新材", "600658": "电子城"}
NOTICE = "因公司涉嫌信息披露违法违规，中国证监会决定对公司立案。"
KEY = "1225735680"


def notice(key=KEY, code="603578", title="股票交易风险提示公告", when=NOW):
    return dict(secCode=code, secName=CODES[code], announcementId=key,
                announcementTime=int(when.timestamp()*1000), announcementTitle=title,
                adjunctUrl=f"finalpage/{when.date()}/{key}.PDF")


@pytest.fixture
def feed(monkeypatch, tmp_path):
    class Fake:
        clock = NOW
        items = [notice()]
        docs = {KEY: "证券代码：603578。" + NOTICE}
        requests = []
        error = None

        @staticmethod
        def tick(seconds=121):
            Fake.clock += timedelta(seconds=seconds)

        @staticmethod
        def run(codes=CODES):
            result = watch.refresh(codes, Fake.clock, tmp_path)
            assert result == json.loads((tmp_path / "issuer-status.json").read_text())
            return result

        @staticmethod
        def get(me, url, form=None):
            Fake.requests.append((url, form))
            me.calls += 1
            if url.endswith("szse_stock.json"):
                return {"stockList": [dict(category="A股", code=c, orgId="abc"+c, zwjc=n)
                                      for c, n in CODES.items()]}
            if form:
                if Fake.error:
                    raise Fake.error
                return dict(totalAnnouncement=len(Fake.items), announcements=Fake.items)
            me.pdfs += 1
            Fake.tick(1)
            return b"%PDF-" + Fake.docs[Path(url).stem].encode()

        @staticmethod
        def receipt(key=KEY):
            return watch._read(tmp_path / "verified-notices" / (key+".json"))

    monkeypatch.setattr(watch, "_now", lambda: Fake.clock)
    monkeypatch.setattr(watch, "_text", lambda b: b[5:].decode())
    monkeypatch.setattr(watch._Network, "get", Fake.get)
    return Fake


def test_incremental_receipts_are_real_and_reused(feed, tmp_path, monkeypatch):
    from scripts import disclosure_watch as dw
    monkeypatch.setattr(dw, "HISTORY", tmp_path / "receipts")
    res = feed.run()
    assert res["status"] == "ready" and res["checked"] == 2
    assert res["active_codes"] == ["603578"] and res["new_ids"] == [KEY]
    assert res["pdf_downloads"] == 1
    receipt = feed.receipt()
    assert receipt["published_at"].endswith("T00:00:00+08:00")
    assert receipt["received_at"] == feed.clock.isoformat() == receipt["available_at"]
    assert dw.reviewed_filings(NOW) == ([], False)
    assert dw.reviewed_filings(feed.clock) == ([receipt], False)
    feed.tick(10)
    cached = feed.run()
    assert cached["requests"] == 0
    assert cached["checked_at_by_code"] == res["checked_at_by_code"]
    feed.tick()
    second = feed.run()
    assert second["requests"] == 1 and second["pdf_downloads"] == 0
    assert feed.requests[-1][1]["seDate"] == "2026-12-21~2026-12-22"
    assert feed.receipt() == receipt


def test_manual_approval_is_immutable_even_on_duplicate_older_event(feed, tmp_path):
    feed.run()
    path = tmp_path / "verified-notices" / f"{KEY}.json"
    hand = feed.receipt()
    hand.pop("verifier")
    hand["available_at"] = (feed.clock+timedelta(minutes=30)).isoformat()
    watch._save(path, hand)
    before = path.read_bytes()
    feed.items.append(notice("1225735678", when=NOW-timedelta(days=1)))
    feed.docs["1225735678"] = feed.docs[KEY]
    feed.tick()
    res = feed.run()
    assert res["active_codes"] == res["new_ids"] == []
    assert len(list(path.parent.glob("*.json"))) == 1 and path.read_bytes() == before


def test_rate_limit_retains_known_warning_and_retries(feed):
    a = feed.run()
    feed.error = httpx.HTTPStatusError("secret", request=httpx.Request("GET","https://example.invalid"),
                                       response=httpx.Response(429))
    feed.tick()
    bad = feed.run()
    assert bad["active_codes"] == ["603578"]
    assert bad["status"] == "missing" and bad["checked_at_by_code"] == {}
    assert bad["errors"] == ["http_429"] and "secret" not in str(bad)
    assert bad["last_success_by_code"] == a["checked_at_by_code"]
    assert bad["retry_after"] >= 300
    feed.tick()
    assert feed.run()["requests"] == 0
    feed.tick(301)
    feed.error = None
    assert feed.run()["checked"] == 2


def test_bad_pdf_or_code_never_advances_the_affected_issuer(feed):
    feed.docs[KEY] = "股票代码：600658。" + NOTICE
    out = feed.run()
    assert out["status"] == "partial"
    assert set(out["checked_at_by_code"]) == {"600658"}
    assert out["pending_codes"] == ["603578"] and not feed.receipt()


@pytest.mark.parametrize("bad", [
    {"adjunctUrl": "finalpage/2026-12-22/../../test.PDF"},
    {"secCode":"600000"},
    {"announcementId":"../test"},
    {"announcementTime": int((NOW+timedelta(days=1)).timestamp()*1000)},
])
def test_wrong_or_future_directory_never_signed(feed, bad):
    feed.items[0].update(bad)
    out = feed.run()
    assert out["checked"] == out["pdf_downloads"] == 0
    assert not feed.receipt()


def test_date_boundary_requires_new_directory_scan_and_expires_price_notice(feed):
    feed.docs[KEY] = "证券代码：603578。公司股票收盘价已连续2个交易日低于1元/股。提示终止上市风险。"
    feed.run()
    assert feed.receipt()["reason"] == watch.PRICE
    feed.tick(86400)
    out = feed.run()
    assert out["active_codes"] == [] and out["requests"] == 2
    assert out["pdf_downloads"] == 0


def test_next_day_explicit_release_is_hash_bound_and_not_backdated(feed, tmp_path):
    feed.items[0]["announcementTitle"] = "关于实施其他风险警示暨停牌的公告"
    feed.docs[KEY] = "证券代码：603578。公司股票将被实施其他风险警示。"
    feed.run()
    prev = feed.receipt()
    key = "1225735691"
    feed.tick(86400)
    feed.docs[key] = "证券代码：603578。2026年12月23日开市起撤销其他风险警示。"
    feed.items.append(notice(key, title="关于撤销其他风险警示暨复牌的公告", when=feed.clock))
    out = feed.run()
    assert out["withdrawn_ids"] == [KEY] and out["active_codes"] == []
    assert feed.receipt() == prev
    assert not watch.withdrawn(prev, NOW, tmp_path)
    assert watch.withdrawn(prev, feed.clock, tmp_path)
    (tmp_path / "issuer-docs" / f"{key}.PDF").write_bytes(b"%PDF-edited")
    assert not watch.withdrawn(prev, feed.clock, tmp_path)


def test_one_day_halt_does_not_carry_to_resumption(feed):
    feed.items[0]["announcementTitle"] = "关于股票停牌的公告"
    feed.docs[KEY] = "证券代码：603578。公司股票于2026年12月22日停牌一天。"
    feed.run()
    assert feed.receipt()["halt_day"] == "2026-12-22"
    feed.tick(86400)
    assert feed.run()["active_codes"] == []


@pytest.mark.parametrize("title,text", [
    ("关于关联方被立案", "中国证监会决定对公司控股股东立案。"),
    ("关于公司实际控制人因非公司事项立案", "中国证监会决定对公司立案。此次立案调查事项与公司无关。"),
    ("关于风险提示", "相关媒体传闻中国证监会决定对公司立案。"),
    ("关于可能被实施退市风险警示的提示", "公司股票可能被实施退市风险警示。"),
    ("关于行政处罚事先告知书", NOTICE),
    ("申请撤销其他风险警示", "公司股票开市起撤销其他风险警示。"),
    ("关于撤销其他风险警示", "2026年12月24日开市起撤销其他风险警示。"),
    ("停牌", "公司股票于2026年12月23日停牌一天。"),
])
def test_deny_ambiguous_third_party_and_future_notices(title,text):
    assert watch._classify(title, watch._norm(text), NOW.date()) == ({},set())


def test_incomplete_pagination_does_not_sign(feed):
    feed.items.append(notice())
    assert feed.run()["checked"] == 0
    assert not feed.receipt()


def test_release_remains_scoped_to_original_report_and_issuer(feed):
    feed.run()
    first = feed.receipt()
    feed.tick(86400)
    feed.items.append(notice("1225735692", code="600658", title="收到结案通知书", when=feed.clock))
    feed.docs["1225735692"] = "证券代码：600658。公司收到中国证监会结案通知书。"
    assert feed.run()["active_codes"] == ["603578"]
    assert feed.receipt() == first


def test_cached_success_never_crosses_code_identity(feed):
    feed.run()
    mismatch = feed.run({"603578": "三星新材同名公司"})
    assert mismatch["checked_at_by_code"] == {}
    assert mismatch["errors_by_code"] == {"603578":"unmatched_roster"}


def test_stale_clock_or_historical_request_cannot_backdate(feed, tmp_path):
    out = watch.refresh(CODES, NOW - timedelta(days=1), tmp_path)
    assert out["errors"] == ["wrong_clock"] and not out["checked_at_by_code"]
    assert not feed.requests


def test_mixed_third_party_investigation_and_issuer_investigation():
    title = "公司、控股股东及实际控制人收到立案告知书的公告"
    text = "因涉嫌信息披露违法违规，中国证监会决定对公司、控股股东及实际控制人立案。"
    risks, _ = watch._classify(title, watch._norm(text), NOW.date())
    assert list(risks) == [watch.INVEST]


def test_confirmed_delisting_warning_is_distinct_from_price_risk(feed):
    feed.items[0]["announcementTitle"] = "关于实施退市风险警示暨股票停牌的公告"
    feed.docs[KEY] = "股票代码：603578。公司股票将被实施退市风险警示。"
    assert feed.run()["active_codes"] == ["603578"]
    assert feed.receipt()["reason"] == watch.STAR


def test_same_issuer_future_release_waits_until_effective_day(feed):
    feed.items[0]["announcementTitle"] = "关于实施其他风险警示的公告"
    feed.docs[KEY] = "证券代码：603578。公司股票将被实施其他风险警示。"
    feed.run()
    feed.tick(86400)
    key = "1225735691"
    feed.items.append(notice(key, title="关于撤销其他风险警示暨复牌的公告", when=feed.clock))
    feed.docs[key] = "证券代码：603578。2026年12月24日开市起撤销其他风险警示。"
    assert feed.run()["active_codes"] == ["603578"]
    feed.tick(86400)
    assert feed.run()["withdrawn_ids"] == [KEY]


def test_corrupt_existing_receipt_cannot_be_reauthorized(feed, tmp_path):
    feed.run()
    path = tmp_path / "verified-notices" / (KEY + ".PDF")
    path.write_bytes(b"%PDF-corrupt")
    out = feed.run()
    assert out["status"] == "missing" and "receipt_invalid" in out["errors"]
    assert path.read_bytes() == b"%PDF-corrupt"


def test_rate_limit_in_one_batch_also_protects_unseen_codes(feed):
    feed.error = httpx.HTTPStatusError("busy",request=httpx.Request("GET","https://example.invalid"),
                                       response=httpx.Response(429))
    assert feed.run({"600658":"电子城"})["retry_after"] == 300
    feed.tick(5)
    out = feed.run({"603578":"三星新材"})
    assert out["requests"] == out["checked"] == 0
    assert out["errors"] == ["rate_limited"]


def test_time_is_per_issuer_and_new_codes_do_not_move_old_receipts(feed):
    first = feed.run()
    feed.tick(20)
    feed.items = []
    second = feed.run({"600658":"电子城"})
    assert second["checked_at_by_code"]["600658"] == first["checked_at_by_code"]["600658"]
    assert set(second["checked_at_by_code"]) == {"600658"}


def test_official_same_code_short_label_and_secondary_reply():
    from scripts import issuer_watch as w
    assert w._same_issuer("XD思维列","思维列控")
    assert not w._same_issuer("ST思维列","思维列控")
    assert not w._same_issuer("XD思维","思维列控")
    assert not w._same_issuer("XD思维列","思维其他")
    attachment=dict(code="603728",date="2026-12-18",title="《关于公司股票交易异常波动的征询函》的回函")
    issuer=dict(attachment,title="股票交易异常波动公告")
    assert w._supplement(attachment,[issuer])
    assert not w._supplement(issuer,[issuer])
    assert not w._supplement(attachment,[dict(issuer,date="2026-12-20")])
    assert not w._supplement(attachment,[dict(issuer,code="603729")])
    assert not w._supplement(attachment,[])
