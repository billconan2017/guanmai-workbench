"""Read-only acceptance against the local Dec 11 archive (live when displayed on recess)."""
import argparse
import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE='http://127.0.0.1:8899/'
DAY='2026-12-11'


def audit(browser, width, mode, out):
    page=browser.new_page(viewport={'width':width,'height':900 if width>720 else 844},
                          is_mobile=width<720,has_touch=width<720,locale='zh-CN')
    page.route('**/*',lambda r:r.continue_() if r.request.method=='GET'
               and r.request.url.startswith(BASE) else r.abort())
    page.set_default_timeout(9000)
    loc=page.locator
    errors=[]
    log=[]
    page.on('pageerror',lambda e:errors.append(str(e)[:150]))

    def record(label, shot=False):
        page.wait_for_timeout(130)
        row=page.evaluate("""()=>({
          overflow:document.scrollingElement.scrollWidth-innerWidth,
          day:document.querySelector('.context-date input')?.value,
          clipped:[...document.querySelectorAll('.study-view .study-card, .study-view button, .study-view .ticker-row > *, .study-view .stage-row > *, .study-view .leader-data > *, .diary-nav button')]
              .filter(x=>x.clientWidth && x.scrollWidth-x.clientWidth>2)
              .map(x=>[x.className,x.innerText.slice(0,25),x.scrollWidth-x.clientWidth]).slice(0,12)
        })""")
        log.append(dict(label=label,**row))
        if shot:
            page.screenshot(path=out/f'{width}-{mode}-{label}.png',full_page=not loc('.wb-drawer').count())
        assert not row['overflow'] and not row['clipped'] and not errors,(label,row,errors)

    def select(aria,label):
        button=loc('[aria-label="'+aria+'"]').get_by_role('button',name=label,exact=True)
        button.click()
        expect(button).to_have_attribute('aria-pressed','true')

    def close(day):
        loc('.wb-drawer .price-canvas canvas').first.wait_for()
        expect(loc('.wb-drawer .chart-date input')).to_have_value(day)
        record('行情'+day)
        loc('.wb-drawer .wb-close').first.click()
        expect(loc('.wb-drawer')).to_have_count(0)

    try:
        page.goto(BASE+f'?page=mood&mode={mode}&day={DAY}',wait_until='domcontentloaded')
        loc('[aria-label="情绪视图"]').get_by_role('button',name='涨停日记').click()
        expect(loc('.diary-headline')).to_contain_text('分歧')
        expect(loc('.wb-nav.active')).to_have_text('涨停日记')
        assert 'page=diary' in page.url and 'panel=cycle' in page.url
        expect(loc('.diary-nav button')).to_have_count(5)
        record('情绪周期',True)
        for n in (5,20,10):
            select('日记时间范围',f'{n} 日')
            expect(loc('.session-day')).to_have_count(n)
            record(f'最近{n}日')
        for title in ('晋级率','封板率','最高板','涨停家数'):
            select('历史走势指标',title)
            record(title+'历史')
        for i,t in enumerate(('早盘前','收盘时','最新收件')):
            select('观点可见时点',t)
            assert ('下周定乾坤' in loc('.notes').inner_text())==(i==2)
            record('收件'+t)
        select('涨停日记视图','涨停梯队')
        expect(loc('.stage-row').first).to_contain_text('11 / 46')
        assert 'panel=ladder' in page.url
        record('晋级率',True)
        loc('.stage-row').filter(has_text='3进4').click()
        expect(loc('.diary-detail')).to_contain_text('无人晋级')
        loc('.promotion-groups button').nth(1).click()
        expect(loc('button.ticker-row')).to_have_count(4)
        record('未晋级')
        loc('button.ticker-row').first.click()
        close('2026-12-10')
        select('涨停研究视图','连板梯队')
        expect(loc('.diary-detail')).to_contain_text('西安饮食')
        record('连板梯队',True)
        loc('.ticker-row[data-code="000721"]').click()
        close(DAY)
        loc('.ladder-row').filter(has_text='首板').click()
        expect(loc('.diary-detail')).to_contain_text('42 只')
        select('涨停研究视图','炸板复盘')
        expect(loc('.diary-detail')).to_contain_text('15 只')
        record('炸板复盘',True)
        select('涨停日记视图','热点演化')
        loc('.industry-row').filter(has_text='电力').click()
        expect(loc('.diary-detail')).to_contain_text('电力')
        expect(loc('.industry-history .session-day')).to_have_count(10)
        loc('.trend-filter button').filter(has_text='扩散').click()
        expect(loc('.industry-row .trend').first).to_have_text('扩散')
        record('热点演化',True)
        select('涨停日记视图','龙头追踪')
        expect(loc('.leader-date-row')).to_have_count(10)
        expect(loc('.leader-today')).to_contain_text('西安饮食')
        record('龙头追踪',True)
        for name in ('同业首板','市场最高','行业最高'):
            target=loc('[aria-label="龙头分组"] button').filter(has_text=name)
            target.click()
            expect(target).to_have_attribute('aria-pressed','true')
            expect(loc('button.leader-data').first).to_be_visible()
            record(name)
        yesterday=loc('.leader-date-row').filter(has=loc('[data-day="2026-12-10"]'))
        expect(yesterday.locator('.leader-name')).to_have_count(2)
        yesterday.locator('[data-code="601579"]').click()
        close('2026-12-10')
        select('涨停日记视图','历史验证')
        assert 'panel=validation' in page.url
        expect(loc('.limit-diary')).to_have_count(0)
        expect(loc('.diary-validation .model')).to_have_count(4)
        expect(loc('.holding-grid.study-cell')).to_have_count(10)
        record('历史验证',True)
        for group in ['热点二进三','退潮中新封板','高潮后转强','冰点后修复']:
            loc('.model').filter(has_text=group).click()
            expect(loc('.validation-layout h3').first).to_contain_text(group)
            loc('.holding-grid.study-cell').nth(9).click()
            expect(loc('.diary-validation')).to_contain_text('近期样本 · T+10')
            record(group)
        select('验证样本','日记行业 · 2026.09 起')
        select('模拟入场','竞价预挂')
        expect(loc('.diary-validation .model')).to_have_count(4)
        expect(loc('.funnel')).to_contain_text('102')
        record('竞价预挂', True)
        page.go_back()
        expect(loc('.leader-layout')).to_be_visible()
        page.goto(BASE+f'?page=mood&panel=diary&mode={mode}&day={DAY}',wait_until='domcontentloaded')
        expect(loc('.diary-headline')).to_be_visible()
        assert 'page=diary' in page.url and 'panel=cycle' in page.url
        record('旧链接')
        loc('.session-day[data-day="2026-12-10"]').click()
        expect(loc('.diary-headline')).to_be_visible()
        expect(loc('.context-date input')).to_have_value('2026-12-10')
        expect(loc('.diary-headline')).to_contain_text('59')
        record('历史日期')
        page.goto(BASE+f'?page=execution&panel=attribution&mode={mode}&day={DAY}',wait_until='domcontentloaded')
        loc('[aria-label="交易归因视图"]').get_by_role('button',name='持仓节奏').click()
        loc('.rhythm-row').first.wait_for()
        expect(loc('.account-stats')).to_contain_text('98,292.32',timeout=16000)
        loc('.page-skeleton').first.wait_for(state='hidden')
        for title in ['按周','按日']:
            select('持仓区间',title)
            record('持仓'+title,True)
        loc('.rhythm-row[data-end="2026-12-10"]').click()
        loc('.rhythm-stock[data-code="000555"]').click()
        close('2026-12-10')
        record('持仓联动')
    except Exception:
        page.screenshot(path=out/f'error-{width}-{mode}.png',full_page=True)
        raise
    finally:
        (out/f'{width}-{mode}.json').write_text(json.dumps(dict(steps=log,errors=errors),ensure_ascii=False,indent=1))
        page.close()
    print(width,mode,len(log),'checks',len(errors),'page errors',flush=True)


if __name__=='__main__':
    args=argparse.ArgumentParser(description=__doc__)
    args.add_argument('--out',required=True,type=Path)
    args.add_argument('--width',type=int,nargs='+',default=[1440,1920,390,320])
    args.add_argument('--mode',choices=['live','review'],default='review')
    opts=args.parse_args()
    opts.out.mkdir(parents=True,exist_ok=True,mode=0o700)
    with sync_playwright() as api:
        browser=api.chromium.launch()
        for width in opts.width:
            audit(browser,width,opts.mode,opts.out)
        browser.close()
