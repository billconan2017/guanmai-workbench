"""Read-only browser acceptance for intraday display using the running 8899 installation."""
import argparse
import json
import re
from datetime import date, datetime, time
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

SHANGHAI = ZoneInfo("Asia/Shanghai")
PAGES = {"overview": "今日总览", "mood": "盘中情绪", "capital": "资金流向",
         "dragon": "龙虎榜", "sector": "板块与竞价"}


def metric_number(text):
    match = re.search(r"\d+(?:\.\d+)?", text.replace(",", ""))
    return float(match[0]) if match else None


def mood_readings(page):
    values = {}
    for key in ("limit_up", "broken", "seal_rate", "up", "down"):
        field = page.locator(f'[data-mood-field="{key}"]').first
        values[key] = field.inner_text()
    numbers = {key: metric_number(value) for key, value in values.items()}
    assert sum(numbers[k] is not None for k in ("limit_up", "broken", "seal_rate")) >= 2, values
    up, broken, rate = (numbers[k] for k in ("limit_up", "broken", "seal_rate"))
    if up is not None and broken is not None and up + broken:
        assert rate is not None and abs(rate - up * 100 / (up + broken)) < 0.051, values
    if broken == 0:
        assert "尚无炸板" in " ".join(values.values())
    return values


def evidence(page, out, name):
    page.screenshot(path=out / (name + ".png"), animations="disabled")
    readings = page.locator('[data-freshness]:visible').evaluate_all("""els => els.map(e=>({
        state:e.dataset.freshness, text:e.innerText.trim(),
        source:e.querySelector('.mf-state')?.title,
        time:e.querySelector('time')?.dateTime,
        gaps:[...e.querySelectorAll('.mf-gaps li')].map(row=>row.textContent.trim())
    }))""")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
    return {"captured_at": datetime.now(SHANGHAI).isoformat(), "url": page.url,
            "data_times": readings, "screenshot": name + ".png"}


def run(base, out, day):
    out.mkdir(parents=True, exist_ok=True)
    report = {"day": day, "viewport": [1440, 900], "pages": {}, "closed_clock": {}, "errors": []}
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width":1440,"height":900}, timezone_id="Asia/Shanghai", locale="zh-CN")
        page = ctx.new_page()
        page.set_default_timeout(16000)
        page.on("pageerror", lambda error: report["errors"].append(str(error)))
        def api(key, trade_day):
            res = ctx.request.get(base + "/api/workbench/" + key, params={"day":trade_day})
            assert res.ok
            return res.json()

        def visit(key):
            page.get_by_role("button", name=PAGES[key], exact=True).first.click()
            expect(page.locator(".context-workbench")).to_have_attribute("data-page", key)
            expect(page.get_by_role("button", name="实时模式")).to_have_attribute("aria-pressed", "true")
            expect(page.locator(".context-date")).not_to_contain_text("历史快照")

        def wait_fields():
            page.wait_for_function("""() => ['limit_up','broken','seal_rate'].filter(k=>/\\d/.test(
              document.querySelector('[data-mood-field="'+k+'"]')?.textContent || '')).length>=2 && !document.querySelector('.mood-summary [data-freshness="loading"]')""")

        info = api("market-mood", day)
        prior = info["previous_day"]
        report["previous_session"] = prior
        page.goto(base + "/?page=overview&mode=live", wait_until="domcontentloaded")
        expect(page.get_by_label("交易日期")).to_have_value(day)
        for key in ("overview", "mood"):
            if key == "mood":
                visit(key)
            wait_fields()
            values = mood_readings(page)
            for breadth_field in ("up", "down"):
                if info.get(breadth_field) is not None:
                    assert metric_number(values[breadth_field]) is not None, values
            report["pages"][key] = {**evidence(page,out,key+"-live"), "metrics":values}
        visit("capital")
        view = page.locator('[data-panel-context="capital"]')
        expect(view).to_have_attribute("data-window", "intraday")
        expect(view.locator(".mp-metrics strong").first).to_be_visible()
        source = view.get_attribute("data-source-day")
        assert source and source <= day
        panel = api("capital-flow", source)
        text = view.inner_text().replace(",", "")
        if source != day:
            assert source in text and ("上一交易日" in text or "最近可用交易日" in text)
        assert "尚未落盘" not in text and str(len(panel["stocks"])) in text
        main_rank = view.locator(".mp-ranking").filter(has_text="个股主力净流入前三")
        expect(main_rank).to_be_visible()
        expect(view.locator(".north-strip")).to_contain_text(source)
        report["pages"]["capital"] = {**evidence(page,out,"capital-live"), "source_day":source,
                                      "sectors":len(panel["sectors"]),"stocks":len(panel["stocks"]),
                                      "northbound":len(panel.get("northbound",[])),
                                      "northbound_note":view.locator(".north-strip").inner_text(),
                                      "stocks_rank":main_rank.inner_text()}
        if source < day:
            view.get_by_role("button", name=re.compile("切到.*复盘")).click()
        else:
            page.get_by_label("交易日期").fill(prior)
        expect(page.get_by_label("复盘日期")).to_be_visible()
        expect(view).to_have_attribute("data-window","archive")
        expect(view.locator(".mp-metrics strong").first).to_be_visible()
        report["pages"]["capital_archive"] = evidence(page,out,"capital-archive")
        page.get_by_role("button", name="实时模式").click()
        visit("dragon")
        view = page.locator('[data-panel-context="dragon"]')
        expect(view.locator(".mp-metrics strong").first).to_be_visible()
        lhb = api("lhb-daily", prior)
        metrics = view.locator(".mp-metrics").inner_text().replace(",", "")
        listed = len({row["code"] for row in lhb["items"]})
        branches = len(lhb["branches"])
        assert prior in view.inner_text() and "今日榜单 18:40 后生成" in view.inner_text()
        assert str(listed) in metrics and str(branches) in metrics
        report["pages"]["dragon"] = {**evidence(page,out,"dragon-live"), "source_day":prior,
                                     "stocks":listed,"branches_last_five_sessions":branches}
        view.get_by_role("button",name=re.compile("今日涨停.*标的工作台")).click()
        expect(page.get_by_label("候选范围")).to_have_value("pool")
        expect(page.locator(".wb-triage button.active")).to_contain_text("全部")
        visit("sector")
        view = page.locator('[data-view="sector-intraday"]')
        blocks = {}
        for key in ("quote","auction"):
            table = view.locator(f'[data-section="{key}"]')
            expect(table.locator("tbody tr").first).to_be_visible()
            blocks[key] = {"visible_rows":table.locator("tbody tr").count(),
                           "heading":table.locator("h3").inner_text(),"coverage":table.locator(".sector-scope").inner_text(),
                           "first_row":table.locator("tbody tr").first.inner_text()}
        assert blocks["auction"]["visible_rows"] >= 20 and blocks["quote"]["visible_rows"] > 0
        report["pages"]["sector"] = {**evidence(page,out,"sector-live"),"tables":blocks}
        for entry in report["pages"]["sector"]["data_times"][:2]:
            assert day in (entry.get("source") or ""), entry
        page.get_by_label("交易日期").fill(prior)
        expect(page.get_by_label("复盘日期")).to_have_value(prior)
        expect(page.locator(".context-date")).to_contain_text("历史快照")
        page.reload(wait_until="domcontentloaded")
        expect(page.get_by_label("复盘日期")).to_have_value(prior)

        closed = datetime.combine(date.fromisoformat(day), time(16,10), SHANGHAI)
        page.clock.set_fixed_time(closed)
        for key in PAGES:
            page.goto(base + "/?" + urlencode({"page":key,"mode":"live"}), wait_until="domcontentloaded")
            body = page.locator(".page-body")
            if key in ("overview","mood"):
                wait_fields()
                expect(body.locator('[data-freshness="closed"]').first).to_be_visible()
            else:
                expect(body.locator("[data-window=archive]")).to_be_visible()
                expect(body.locator(".market-panel .mp-metrics,.market-panel .wb-empty-state").first).to_be_visible()
            report["closed_clock"][key] = {"fixed_browser_time":closed.isoformat(),
                                           "text":body.inner_text()[:220]}
        assert not report["errors"], report["errors"]
        browser.close()
    (out/"盘中展示实测.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v.get("metrics") or v.get("tables") or v.get("source_day") or v.get("url")
                      for k,v in report["pages"].items()},ensure_ascii=False))
    print("After-hours UI checks:",len(report["closed_clock"]), "JavaScript errors:",len(report["errors"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8899")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--day", default=datetime.now(SHANGHAI).date().isoformat())
    args = parser.parse_args()
    run(args.base.rstrip("/"),args.output,args.day)
