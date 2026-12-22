#!/usr/bin/env python3
"""Measure the published workbench in Chromium and save a viewport screenshot per page."""
import argparse
import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

PAGES = ["auction", "overview", "screen", "execution", "mood", "review", "dragon",
         "capital", "sector", "replay", "research", "plans", "strategy", "data", "system"]
REVIEW = {"auction", "dragon", "capital", "sector", "mood", "review", "replay"}
LIMITS = {"overview": 940, **dict.fromkeys(["screen", "mood", "auction", "sector",
          "system", "dragon", "capital"], 1020), **dict.fromkeys(["execution", "review",
          "replay", "data", "strategy"], 1460)}
SIZES = [(1440, 900), (1920, 1080)]
MEASURE = """() => {
  const doc = document.scrollingElement, content = document.querySelector('.context-content')
  const info = el => ({
    height: Math.round(el.getBoundingClientRect().height),
    class: el.className || el.tagName.toLowerCase(),
    text: (el.innerText || '').replace(/\\s+/g,' ').trim().slice(0,30)
  })
  const wrappers = new Set(['page-scroll','page-fixed','page-frame','overview-dashboard','review-report-layout','review-companion','market-panel','replay-space','strategy-workflow','data-workspace','system-monitor'])
  const blocks = []
  function visit(el) {
    for (const child of el.children) {
      if (!child.getClientRects().length) continue
      if (Array.from(child.classList).some(c => wrappers.has(c))) visit(child)
      else blocks.push(info(child))
    }
  }
  visit(content)
  return {
    scrollHeight: doc.scrollHeight, innerHeight, scrollWidth: doc.scrollWidth,
    clientWidth: doc.clientWidth, contentHeight: Math.round(content.getBoundingClientRect().height),
    routeKey: document.querySelector('.context-workbench')?.dataset.page,
    page: document.querySelector('.wb-topnav [aria-current="page"]')?.innerText,
    mode: document.querySelector('.context-workbench')?.dataset.context,
    top3: blocks.sort((a,b)=>b.height-a.height).slice(0,3),
    scrollAreas: Array.from(content.querySelectorAll('*')).filter(el=>
      el.clientHeight && el.scrollHeight>el.clientHeight+1 && /auto|scroll/.test(getComputedStyle(el).overflowY)
    ).map(el=>({class:el.className, visible:el.clientHeight, full:el.scrollHeight})).slice(0,12)
  }
}"""


async def measure(browser, width, height, base, directory):
    context = await browser.new_context(viewport={"width": width, "height": height},
                                        device_scale_factor=1, locale="zh-CN")
    result = []
    try:
        for key in PAGES:
            page = await context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            mode = "review" if key in REVIEW else "live"
            row = dict(key=key, width=width, height=height)
            try:
                response = await page.goto(f"{base}/?mode={mode}&page={key}",
                                           wait_until="domcontentloaded", timeout=25000)
                await page.locator(".context-content").wait_for()
                await page.wait_for_timeout(2500)
                row.update(await page.evaluate(MEASURE))
                name = f"{key}-{mode}-{width}.png"
                await page.screenshot(path=directory/name, animations="disabled")
                row["screenshot"] = name
                limit = LIMITS.get(key, height) if width == 1440 else height
                row["limit"] = limit
                row["pass"] = (response is not None and response.ok and row["mode"] == mode
                               and row["page"] and row["routeKey"] == key and not errors and row["scrollWidth"] <= row["clientWidth"]
                               and (limit is None or row["scrollHeight"] <= limit)
                               and (key != "overview" or width != 1440 or row["contentHeight"] <= 700))
                row["errors"] = errors
            except Exception as exc:
                row.update({"pass": False, "errors": [str(exc), *errors]})
            finally:
                await page.close()
            result.append(row)
    finally:
        await context.close()
    return result


async def run(args):
    args.output_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            groups = await asyncio.gather(*(measure(browser,w,h,args.base_url.rstrip("/"),
                                                    args.output_dir) for w,h in SIZES))
        finally:
            await browser.close()
    rows = [r for group in groups for r in group]
    (args.output_dir/"measurements.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    lines = ["| 页面 | 视口 | 整页高 | 内容区高 | 页面宽 / 可用宽 | 最高三个内容块（像素、类、前30字） | 结果 |",
             "|---|---:|---:|---:|---:|---|---|"]
    for r in rows:
        blocks = "<br>".join(f"{e['height']} {e['class']} {e['text']}".replace("|", "／")
                              for e in r.get("top3", []))
        lines.append(f"| {r['key']} | {r['width']}×{r['height']} | {r.get('scrollHeight','—')} | "
                     f"{r.get('contentHeight','—')} | {r.get('scrollWidth','—')}/{r.get('clientWidth','—')} | "
                     f"{blocks} | {'通过' if r['pass'] else '失败'} |")
    table = "\n".join(lines)
    (args.output_dir/"逐页测量.md").write_text(table+"\n")
    print(table)
    return 0 if all(r["pass"] for r in rows) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8899")
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/guanmai-layout-measurements"))
    raise SystemExit(asyncio.run(run(parser.parse_args())))
