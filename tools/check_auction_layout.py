"""Click the actual boards across the desktop breakpoint. Read-only, accepts a live local URL."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright, expect


def audit(url, day, out):
    out.mkdir(parents=True,exist_ok=True)
    checks, errors = [], []
    with sync_playwright() as w:
        browser=w.chromium.launch()
        for mode in ('live','review'):
            p=browser.new_page(viewport={'width':1920,'height':1080})
            p.set_default_timeout(8000)
            p.on('pageerror',lambda e: errors.append(str(e)[:125]))
            p.goto(f'{url}/?mode={mode}&page=auction'+(f'&day={day}' if mode=='review' else ''))
            nav=p.locator('.auction-nav')
            nav.wait_for()
            keys=nav.locator('.auction-choices button').evaluate_all('xs => xs.map(x=>x.dataset.tab)')
            if len(keys)!=10:
                raise RuntimeError(f'Expected 10 boards, found {keys}')
            for width in (1920,1499,1500,1536,2560,1440,1024,390,320):
                p.set_viewport_size(dict(width=width,height=1080 if width>=1500 else 900))
                for key in keys:
                    btn=nav.locator(f'button[data-tab="{key}"]')
                    btn.click()
                    expect(btn).to_have_attribute('aria-pressed','true')
                    s=p.locator(f'.mp-table-section[data-section="{key}"]')
                    s.wait_for()
                    metrics=s.evaluate("""s=>{
                        const root=s.closest('.market-panel'), n=root.querySelector('.auction-nav');
                        const r=root.getBoundingClientRect(), a=n.getBoundingClientRect(), b=s.getBoundingClientRect();
                        const grid=s.querySelector('.mp-scroll');
                        return {w:Math.round(b.width), expected:Math.round(r.width), offset:b.left-r.left,
                          navWidth:a.width, gap:b.top-a.bottom, rows:s.querySelectorAll('tbody tr').length,
                          overflow:Math.max(document.documentElement.scrollWidth-innerWidth,s.scrollWidth-s.clientWidth,
                            grid?grid.scrollWidth-grid.clientWidth:0), label:s.getAttribute('aria-label'),
                          title:s.querySelector('h3').textContent, content:s.innerText.trim().length};
                    }""")
                    checks.append(dict(mode=mode,viewport=width,key=key,**metrics))
                    if (abs(metrics['offset'])>1 or metrics['gap']<0 or metrics['gap']>32
                        or abs(metrics['navWidth']-metrics['expected'])>2 or metrics['overflow']>1
                        or abs(metrics['w']-metrics['expected'])>2 or not metrics['content']
                        or metrics['label'] not in metrics['title']):
                        errors.append(checks[-1])
                    if width==1920 or width==390 and key in ('amount','auctions'):
                        if width==390:
                            s.scroll_into_view_if_needed()
                        p.screenshot(path=out/f'{mode}-{key}-{width}.png')
                    if width==1920 and metrics['rows'] and key not in ('auctions','one'):
                        link=s.locator('tbody .mp-stock').first
                        code=link.locator('small').inner_text()
                        link.click()
                        drawer=p.locator('.wb-drawer')
                        expect(drawer).to_contain_text(code)
                        drawer.locator('.wb-close').first.click()
                        drawer.wait_for(state='hidden')
                        expect(btn).to_have_attribute('aria-pressed','true')
                print(mode,width,'checked',len(keys),'errors',len(errors),flush=True)
            p.close()
        browser.close()
    (out/'layout.json').write_text(json.dumps(dict(checks=checks,errors=errors),ensure_ascii=False,indent=2))
    if errors:
        print(errors[:3])
        raise SystemExit(1)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--url',default='http://127.0.0.1:8899')
    parser.add_argument('--day',required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    audit(args.url,args.day,args.out)
