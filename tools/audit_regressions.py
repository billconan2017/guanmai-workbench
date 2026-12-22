"""Read-only browser checks for the workbench's market views and action controls."""
from __future__ import annotations

import argparse
import asyncio
import json
from urllib.parse import parse_qs, urlencode, urlparse

from playwright.async_api import async_playwright, expect


async def regressions(browser, base_url, *, review_day="2026-12-08", compare_day="2026-12-07"):
    """Exercise isolated UI scenarios on two populated trading days. No collection/trade requests."""
    checks, errors = [], []
    base = base_url.rstrip("/")

    async def run(name, case, *, touch=False):
        context = await browser.new_context(
            locale="zh-CN", timezone_id="Asia/Shanghai", has_touch=touch, is_mobile=touch,
            viewport={"width": 390 if touch else 1440, "height": 844 if touch else 900},
        )
        page = await context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda error: errors.append({"check": name, "error": str(error)}))

        async def navigate(key, mode="review", day=review_day):
            query = {"page": key, "mode": mode}
            if mode == "review":
                query["day"] = day
            await page.goto(base + "/?" + urlencode(query), wait_until="domcontentloaded")
            await expect(page.locator(".context-workbench")).to_have_attribute("data-page", key)

        try:
            result = await case(page, navigate)
            checks.append({"name": name, "passed": True, "actual": result})
        except Exception as error:
            checks.append({"name": name, "passed": False, "error": str(error)})
        finally:
            await context.close()

    async def sector_sort(page, visit):
        await visit("sector")
        button = page.get_by_role("button", name="按板块排序", exact=True)
        await button.wait_for()
        table = page.locator(".mp-table[data-section]")
        cell = table.locator("tbody tr").first.locator("td").nth(1)
        names, directions = [await cell.inner_text()], []
        for _ in range(2):
            await button.click()
            names.append(await cell.inner_text())
            directions.append(await button.locator("..").get_attribute("aria-sort"))
        assert names[0] != names[1] and names[1] != names[2], names
        assert set(directions) == {"ascending", "descending"}, directions
        return {"first_rows": names, "directions": directions}

    async def selectors(page, visit, key):
        await visit(key)
        nav = page.locator('nav[aria-label="情绪视图" i]') if key == "mood" else page.locator('nav[aria-label="行情栏目"]')
        targets = (["up", "broken", "strong", "breadth", "summary", "up"] if key == "mood"
                   else ["amount", "change", "one", "auctions", "summary", "amount"])
        result = {}
        for target in targets:
            control = nav.locator(f'[data-tab="{target}"]')
            await control.click()
            await expect(control).to_have_attribute("aria-pressed", "true")
            await expect(nav.locator('[aria-pressed="true"]')).to_have_count(1)
            if target == "breadth":
                panel = page.locator(".mood-desk")
                await expect(panel).to_be_visible()
                actual = {"title": await panel.locator(".mood-heading h2").inner_text()}
            elif target == "summary":
                panel = page.locator(".mp-summary-table")
                await expect(panel).to_be_visible()
                actual = {"title": await panel.locator("h3").inner_text()}
            else:
                panel = page.locator(f'.mp-table-section[data-section="{target}"]')
                await expect(panel).to_be_visible()
                rows = panel.locator(".mp-table tbody tr")
                first = await rows.first.inner_text() if await rows.count() else None
                actual = {"first_row": first, "rendered_rows": await rows.count()}
                if not first:
                    actual["empty_state"] = await panel.locator(".wb-empty-state").inner_text()
            result[target] = actual
        expected_data = ["up", "broken", "strong"] if key == "mood" else ["amount", "change"]
        first_rows = [result[t]["first_row"] for t in expected_data]
        assert all(first_rows) and len(set(first_rows)) == len(first_rows), first_rows
        return result

    async def tooltip(page, visit, *, touch=False):
        await visit("execution", "live")
        button = page.locator(".help-tip button").first
        popover = page.get_by_role("tooltip")
        if touch:
            await button.tap()
        else:
            await button.click()
            await page.mouse.move(1, 1)
        await expect(popover).to_be_visible()
        label = (await popover.inner_text()).strip()
        assert label, "帮助正文为空"
        box = await popover.bounding_box()
        assert box and 0 <= box["x"] and box["x"] + box["width"] <= page.viewport_size["width"] + 1, box
        if touch:
            await page.locator("h1").tap()
        else:
            await page.locator("h1").click()
        await expect(popover).to_have_count(0)
        if not touch:
            await button.focus()
            await page.keyboard.press("Enter")
            await expect(popover).to_be_visible()
            await page.keyboard.press("Escape")
            await expect(popover).to_have_count(0)
        return {"text": label, "box": box, "outside_closed": True, "keyboard": not touch}

    async def guarded_reset(page, visit):
        await visit("screen", "live")
        search = page.get_by_label("搜索股票", exact=True)
        await search.fill("000555")
        reset = page.locator('button[data-action="reset"]').first
        messages = []

        async def dialog(d):
            messages.append(d.message)
            if len(messages) == 1:
                await d.dismiss()
            else:
                await d.accept()

        page.on("dialog", dialog)
        await reset.click()
        await expect(search).to_have_value("000555")
        await reset.click()
        await expect(search).to_have_value("")
        assert len(messages) == 2
        return {"cancel_then_accept": messages}

    async def contexts(page, visit):
        await visit("overview", "live")
        await expect(page.locator(".context-clock time")).to_be_visible()
        await page.locator(".wb-topnav").get_by_role("button", name="复盘报告", exact=True).click()
        await expect(page.locator(".context-workbench")).to_have_attribute("data-context", "review")

        async def evidence(day):
            # Include selected tickers and business values, excluding the date control, clock and headers.
            control = page.get_by_label("复盘日期", exact=True)
            await control.fill(day)
            await expect(page.locator(".review-board h3").first).to_contain_text(day)
            rows = page.locator(".review-list>button")
            await expect(rows.first).to_be_visible()
            await expect(page.locator(".review-notebook textarea")).to_be_disabled()
            assert parse_qs(urlparse(page.url).query).get("day") == [day], page.url
            return await rows.all_inner_texts()

        first, second = await evidence(review_day), await evidence(compare_day)
        assert first != second, "两个日期完整候选内容相同"
        await page.locator(".wb-topnav").get_by_role("button", name="标的工作台", exact=True).click()
        await expect(page.locator(".context-workbench")).to_have_attribute("data-context", "review")
        await page.get_by_label("搜索股票", exact=True).fill("000555")
        writes = page.locator('button[data-action="write"],button[data-action="reset"]')
        await expect(writes.first).to_be_visible()
        info = []
        for button in await writes.all():
            await expect(button).to_be_disabled()
            await expect(button).to_have_attribute("title", "历史记录只读")
            info.append(await button.inner_text())
        assert len(info) >= 2
        await page.get_by_role("button", name="实时模式", exact=True).click()
        await expect(page.locator(".context-workbench")).to_have_attribute("data-context", "live")
        await expect(page.locator(".context-clock time")).to_be_visible()
        return {"selected_days": [review_day, compare_day],
                "first_picks": [first[0], second[0]], "disabled_controls": info,
                "live_clock_restored": True}

    await run("板块列双向排序", sector_sort)
    await run("情绪五项与股池首行", lambda p, go: selectors(p, go, "mood"))
    await run("竞价概览与四个明细", lambda p, go: selectors(p, go, "auction"))
    await run("帮助点击、点击外部与键盘", tooltip)
    await run("移动端帮助与点击外部", lambda p, go: tooltip(p, go, touch=True), touch=True)
    await run("筛选重置取消与确认", guarded_reset)
    await run("实时、复盘、改日期与只读", contexts)
    return {"passed": all(x["passed"] for x in checks) and not errors,
            "checks": checks, "browser_errors": errors}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8899")
    parser.add_argument("--review-day", default="2026-12-08")
    parser.add_argument("--compare-day", default="2026-12-07")
    args = parser.parse_args()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            result = await regressions(browser, args.base_url, review_day=args.review_day, compare_day=args.compare_day)
        finally:
            await browser.close()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
