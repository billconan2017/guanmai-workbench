"""Local fixtures only. No sockets, DB or writes to the live warehouse."""

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import disclosure_watch as risk

CODE = "600111"
NAME = "甲方科技"
NOW = "2026-12-22T09:35:00+08:00"


class TestResearchOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "source"
        (self.root / "news").mkdir(parents=True)
        self.history = Path(self.tmp.name) / "archive"
        ctx = patch.multiple(risk, ROOT=self.root, HISTORY=self.history)
        ctx.start()
        self.addCleanup(ctx.stop)
        self.listing()

    def listing(self, stamp="2026-12-21T08:00:00+08:00", name=NAME):
        item = {
            "source": "youzi",
            "source_api": "codes_个股",
            "fetched_at": stamp,
            "ok": True,
            "status": "ready",
            "rows": [{"code": CODE + ".SH", "name": name}],
        }
        (self.root / "codes_个股.json").write_text(json.dumps(item, ensure_ascii=False))

    def news(
        self,
        day="2026-12-21",
        pub="16:58:11",
        rx="22:00:34",
        title=None,
        body=None,
        code=CODE + ".SH",
        identifier=None,
    ):
        title = title or NAME + "：公司股票将被实施其他风险警示"
        body = body or (NAME + "(" + code + ")公告称，公司股票将被实施其他风险警示。")
        row = {
            "title": title,
            "summary": body,
            "date": day,
            "show_time": day + " " + pub,
            "id": identifier or day,
            "media": "要闻",
        }
        item = {
            "day": day,
            "fetched_at": day + "T" + rx + "+08:00",
            "status": "ready",
            "ok": True,
            "source": "youzi",
            "source_api": "news",
            "rows": [row],
        }
        (self.root / "news" / (day + ".json")).write_text(json.dumps(item, ensure_ascii=False))

    def items(self, when=NOW):
        return risk.collect(when)["items"]

    def test_visible_only_after_receipt(self):
        self.news()
        self.assertFalse(self.items("2026-12-21 22:00:33"))
        self.assertEqual(self.items("2026-12-21 22:00:34")[0]["code"], CODE)
        self.assertFalse(self.history.exists())

    def test_local_timezone(self):
        self.news()
        self.assertEqual(self.items(datetime(2026, 12, 22, 1, 35, tzinfo=UTC)), self.items())

    def test_wrong_ticker_exchange_or_unbound(self):
        for code in ("000123.SZ", CODE + ".SZ", "ABC123", CODE + "0.SH"):
            self.news(code=code)
            self.assertFalse(self.items())

    def test_ambiguous_title_and_multi(self):
        self.news(body=NAME + "(" + CODE + ".SH)与第二家(000002.SZ)联动，后者收到行政处罚事先告知书。")
        self.assertFalse(self.items())

    def test_not_suspension(self):
        for desc in [
            "澄清将被实施其他风险警示传闻",
            "未被实施其他风险警示",
            "已撤销其他风险警示",
            "公司股票不再实施其他风险警示",
            "不会被实施退市风险警示",
            "拟申请撤销其他风险警示",
            "公司股票是否会被实施退市风险警示？",
            "公司尚未收到行政处罚事先告知书",
            "股东收到行政处罚事先告知书",
            "子公司收到行政处罚决定书",
            "公司收到针对控股股东的行政处罚决定书",
            "今日复牌",
            "公司可能被终止上市",
            "公司已撤销其他风险警示",
            "公司未收到立案告知书",
        ]:
            with self.subTest(desc=desc):
                self.news(title=NAME + "：" + desc, body=NAME + "(" + CODE + ".SH)公告称，" + desc)
                self.assertFalse(self.items())

    def test_prior_code_confirmation(self):
        self.news()
        self.news(
            day="2026-12-22",
            pub="00:27:45",
            rx="10:10:35",
            title=NAME + " 今日停牌一天",
            body=NAME + "公告称，公司股票将于12月22日停牌一天，12月23日起实施其他风险警示。",
        )
        self.assertEqual(len(self.items()[0]["events"]), 1)
        x = self.items("2026-12-22 10:11:00")[0]
        self.assertEqual(len(x["events"]), 2)
        self.assertIn("12月22日停牌一天", x["detail"])
        self.assertEqual(x["intraday_at"], "2026-12-22T10:10:35+08:00")

    def test_name_alone_cannot_block(self):
        self.news(body=NAME + "公告称，公司股票将被实施其他风险警示。")
        self.assertFalse(self.items())

    def test_stale_suspension(self):
        self.news(title=NAME + " 今日停牌一天", body=NAME + "(" + CODE + ".SH)公告称，今日停牌一天")
        self.assertFalse(self.items())
        self.assertEqual(self.items("2026-12-21 22:10:00")[0]["reason"], "停牌")

    def test_future_stamp(self):
        self.news(pub="22:00:35")
        self.assertFalse(self.items())

    def test_reset(self):
        self.news()
        self.news(
            day="2026-12-22",
            pub="08:05:02",
            rx="08:10:00",
            title=NAME + "已撤销其他风险警示",
            body=NAME + "(" + CODE + ".SH)公告称，已撤销其他风险警示",
        )
        self.assertFalse(self.items())
        self.assertTrue(risk.collect(NOW)["releases"])

    def test_archive_readonly(self):
        self.news()
        self.assertEqual(risk.archive(NOW), 2)
        self.assertEqual(risk.archive(NOW), 0)
        paths = sorted(self.history.iterdir())
        mt = [p.stat().st_mtime_ns for p in paths]
        self.news(rx="23:10:00")
        self.listing(stamp="2026-12-22T08:00:00+08:00", name="ST甲方")
        self.assertEqual(self.items()[0]["received_at"], "2026-12-21T22:00:34+08:00")
        self.assertEqual([p.stat().st_mtime_ns for p in paths], mt)

    def test_malformed(self):
        (self.root / "news/2026-12-22.json").write_text("bad json")
        self.assertEqual(risk.collect(NOW)["status"], "missing")

    def test_disallow_missing(self):
        self.assertRaises(ValueError, risk.collect, None)

    def test_publish_private_sources(self):
        self.news()
        path = self.root / "public" / "risk.json"
        risk.publish(NOW, path)
        data = json.loads(path.read_text())
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["items"][0]["code"], CODE)
        self.assertEqual(data["items"][0]["received_at"], "2026-12-21T22:00:34+08:00")
        for key in ["events", "title", "summary", "id", "media", "source", "sha256"]:
            self.assertNotIn(key, data["items"][0])
        self.assertEqual(len(list(path.parent.iterdir())), 1)

    def test_private_events_separate_and_replaced(self):
        self.news(body=NAME + "(" + CODE + ".SH)被实施其他风险警示，但未触及重大违法强制退市情形。")
        web = self.root / 'public' / 'notice.json'
        risk.publish(NOW, web)
        private = self.history.parent / 'current.json'
        self.assertEqual(private.stat().st_mode & 0o077, 0)
        self.assertEqual(json.loads(private.read_text())['items'][0]['events'][0]['code'], CODE)
        self.assertNotIn('events', json.loads(web.read_text())['items'][0])

    def test_publish_missing(self):
        self.assertEqual(risk.publish(NOW, self.root / "out.json")["status"], "missing")


if __name__ == "__main__":
    unittest.main()
