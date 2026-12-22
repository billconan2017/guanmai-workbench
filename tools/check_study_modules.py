"""Read-only checks against a running local workbench with historical fixtures."""
import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright, expect


BASE = 'http://127.0.0.1:8899/'
DAY = '2026-12-11'
SIZES = {390:844, 1440:900, 1920:1080}


def check(browser, out, width, mode):
    page = browser.new_page(viewport=dict(width=width,height=SIZES[width]),locale='zh-CN',
                            is_mobile=width<600,has_touch=width<600)
    page.set_default_timeout(9000)
    errors, log = [], []
    page.on('pageerror',lambda e: errors.append(str(e)[:200]))
    page.route('**/*', lambda r: r.continue_() if r.request.method == 'GET'
               and r.request.url.startswith(BASE) else r.abort())
    loc = page.locator

    def goto(name, extra=''):
        page.goto(f'{BASE}?page={name}&mode={mode}&day={DAY}'+extra,wait_until='domcontentloaded')

    def record(label, capture=False):
        page.wait_for_timeout(120)
        dims = page.evaluate("""() => {
            const root=document.scrollingElement
            const cards=Array.from(document.querySelectorAll('.study-view .study-card,.wb-drawer'))
            return {width:innerWidth, height:root.scrollHeight, overflow:root.scrollWidth-root.clientWidth,
              clipped:cards.filter(x=>x.scrollWidth-x.clientWidth>2).map(x=>x.className),
              text:(document.querySelector('.wb-drawer,.study-view')?.innerText || '').slice(0,95)}
        }""")
        log.append(dict(name=label,**dims))
        if capture:
            page.screenshot(path=out/f'{label}-{mode}-{width}.png',full_page=not loc('.wb-drawer').count())
        assert dims['overflow'] <= 1 and not dims['clipped'], (label,dims)
        assert not errors, errors

    def toggle(group,text):
        b=loc(group).get_by_role('button',name=text,exact=True)
        b.click()
        expect(b).to_have_attribute('aria-pressed','true')

    def drawer():
        loc('.wb-drawer .price-canvas canvas').first.wait_for()
        record('stock')
        loc('.wb-drawer .wb-close').first.click()
        expect(loc('.wb-drawer')).to_have_count(0)

    try:
        goto('sector')
        toggle('.view-bar','板块演化')
        for kind in ('行业','概念','竞价板块'):
            toggle('.evolution .study-tools',kind)
            for n in (5,20,10):
                toggle('.evolution .study-tools',f'{n} 日')
                expect(loc('.rank-row.dates span')).to_have_count(n+1)
                loc('.leader').first.wait_for()
                record(f'{kind}{n}',n==10)
        toggle('.evolution .study-tools','行业')
        loc('.rank-cell').first.wait_for()
        loc('.rank-row').nth(2).locator('.rank-cell').nth(-2).click()
        expect(loc('.evolution-detail')).to_contain_text('2026-12-10')
        loc('.leader').first.click()
        expect(loc('.chart-date input')).to_have_value('2026-12-10')
        drawer()
        loc('.evolution input').fill('电力')
        loc('.rank-row').nth(1).locator('.rank-cell').last.click()
        expect(loc('.evolution-detail h3').first).to_have_text('电力')
        record('filter')
        toggle('.view-bar','收盘归档')
        expect(loc('.evolution')).to_have_count(0)
        goto('execution')
        toggle('.account-tabs','交易归因')
        loc('.profit-row').first.wait_for()
        expect(loc('.attribution .study-stats')).to_contain_text('-1,707.68')
        expect(loc('.account-stats')).to_contain_text('98,292.32')
        record('归因',True)
        for axis in ('来源','形态','持有期','离场','个股'):
            toggle('.attribution',axis)
            record(axis)
        loc('.attribution .profit-row').filter(has_text='神州信息').click()
        expect(loc('.fill')).to_have_count(3)
        expect(loc('.fill-trace')).to_contain_text('减仓')
        loc('.fill').nth(1).locator('summary').click()
        record('减仓',True)
        loc('.fill button').first.click()
        drawer()
        toggle('.attribution','当日')
        expect(loc('.attribution')).to_contain_text('当日没有成交')
        loc('.profit-track button').nth(-2).click()
        expect(loc('.attribution .study-stats')).to_contain_text('-810.41')
        assert 'day=2026-12-10' in page.url
        record('前日')
        goto('strategy')
        toggle('.summary-sections','策略实验室')
        loc('.archive').first.wait_for()
        expect(loc('.lab')).to_contain_text('策略冻结')
        record('实验室',True)
        loc('.gate-row').last.locator('button').nth(2).click()
        expect(loc('.gate-board .study-note')).to_contain_text('候选完整桶')
        choices=loc('.archive')
        for i in range(choices.count()):
            choices.nth(i).click()
            expect(loc('.archive-picks b')).to_have_text(choices.nth(i).locator('b').inner_text())
        loc('.archive-picks select').select_option(index=2)
        loc('.archive-info summary').first.click()
        record('档案对照',True)
        loc('.lab nav button').nth(1).click()
        expect(loc('.protocol')).to_contain_text('滚动留出')
        expect(loc('.paired')).to_have_count(0)
        record('样本外')
        goto('overview','&stock=002570')
        loc('.minute-evidence button.industry').first.wait_for()
        expect(loc('.minute-evidence').first).to_contain_text('进入观察')
        for cls in ('benchmark','industry'):
            b=loc('.minute-evidence .'+cls).first
            for active in ['false','true']:
                b.click()
                expect(b).to_have_attribute('aria-pressed',active)
        loc('.price-canvas canvas').first.wait_for()
        page.wait_for_timeout(350)
        record('分时联动',True)
        loc('.wb-close').first.click()
        if mode=='review':
            goto('review')
            for i,k in enumerate(('cycle','evolution','attribution','lab')):
                loc('.study-shortcuts button').nth(i).click()
                loc('.study-view .study-card').first.wait_for()
                assert parse_qs(urlsplit(page.url).query)['panel']==[k]
                if k=='cycle':
                    assert parse_qs(urlsplit(page.url).query)['page']==['diary']
                record('shortcut-'+k)
                page.go_back()
                loc('.study-shortcuts').wait_for()
    except Exception:
        page.screenshot(path=out/f'error-{width}-{mode}.png')
        raise
    finally:
        (out/f'{width}-{mode}.json').write_text(json.dumps(dict(steps=log,errors=errors),
            ensure_ascii=False,indent=2))
        page.close()
    print(mode,width,len(log),'states',len(errors),'page errors',flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--mode', choices=['review','live'], default='review')
    parser.add_argument('--width', type=int, choices=list(SIZES), nargs='+',default=list(SIZES))
    args=parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=True)
    with sync_playwright() as p:
        browser=p.chromium.launch()
        for width in args.width:
            check(browser,args.out,width,args.mode)
        browser.close()


if __name__=='__main__':
    main()
