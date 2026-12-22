"""Verify dated archive pages in Chromium. Records rendered excerpts and the matching local API results."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlencode
from playwright.sync_api import sync_playwright

DAYS = ("2026-12-04","2026-12-03","2026-12-02","2026-11-27","2026-11-25")
ENDPOINTS = {"capital":"capital-flow","sector":"auction-review","replay":"simulation-account"}


def inspect(base, output):
    output.mkdir(parents=True,exist_ok=True)
    report=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        page=browser.new_page(viewport={"width":1440,"height":900},timezone_id="Asia/Shanghai")
        for day in DAYS:
            for name,api in ENDPOINTS.items():
                response=page.request.get(base+"/api/workbench/"+api,params={"day":day})
                data=response.json()
                page.goto(base+"/?"+urlencode(dict(page=name,mode="review",day=day)),wait_until="domcontentloaded")
                page.wait_for_selector(".context-content")
                if name=="replay":
                    page.wait_for_selector(".replay-space .account-summary, .replay-space .wb-empty",timeout=6000)
                else:
                    page.wait_for_selector('.market-panel[aria-busy="false"]',timeout=6000)
                    page.wait_for_function("() => document.querySelector('.context-content')?.innerText.trim().length>40")
                content=page.locator(".context-content").inner_text()
                rows=(len(data.get("sectors",[]))+len(data.get("stocks",[]))+len(data.get("grabs",[])))
                if name=="replay":
                    rows=sum(x.get("day")==day for x in data.get("days",[]))
                day_matched=data.get("day")==day if name!="replay" else bool(rows)
                available=data.get("available_from")
                named_gap=bool(data.get("not_backfillable") and available and str(available) in content)
                has_data=bool(rows and day_matched and (page.locator(".context-content tbody tr").count()
                                or page.locator(".account-summary,.mp-metrics").count()))
                report.append(dict(day=day,page=name,http=response.status,api_status=data.get("status"),
                                rows=rows,not_backfillable=data.get("not_backfillable"),available_from=available,
                                rendered=content[:600],passed=response.ok and (has_data or named_gap)))
                if day==DAYS[0]:
                    page.screenshot(path=output/f"{day}-{name}.png",animations="disabled")
        browser.close()
    (output/"历史五日十五页.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
    for r in report:
        print(r["day"],r["page"],r["http"],r["rows"],r["not_backfillable"],r["available_from"],r["passed"],flush=True)
    return all(r["passed"] for r in report)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--base",default="http://127.0.0.1:8899")
    parser.add_argument("--output",required=True,type=Path)
    a=parser.parse_args()
    raise SystemExit(0 if inspect(a.base,a.output) else 1)
