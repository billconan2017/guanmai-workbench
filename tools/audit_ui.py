#!/usr/bin/env python3
"""Read-only Chromium acceptance for Guanmai. Writes four JSON reports and eight screenshots."""
import argparse
import asyncio
import colorsys
from collections import Counter
from io import BytesIO
import json
from pathlib import Path
from statistics import median

from PIL import Image
from playwright.async_api import async_playwright

from measure_layout import PAGES, REVIEW, SIZES
from audit_transport import PageReads

SUMMARY = {'overview','execution','mood','auction','sector','system','strategy','review'}
SCREENSHOTS = {'overview','execution','mood','auction','sector','plans','data'}
METRICS = Path(__file__).with_name('audit_metrics.js').read_text()


def lab(rgb):
    def linear(n):
        n/=255
        return n/12.92 if n<=.04045 else ((n+.055)/1.055)**2.4
    r,g,b=map(linear,rgb[:3])
    axes=((.4124564*r+.3575761*g+.1804375*b)/.95047,
          .2126729*r+.7151522*g+.072175*b,
          (.0193339*r+.119192*g+.9503041*b)/1.08883)
    x,y,z=[n**(1/3) if n>(6/29)**3 else n/(3*(6/29)**2)+4/29 for n in axes]
    return 116*y-16,500*(x-y),200*(y-z)


def palette(raw):
    canvas=raw['tokens']['canvas'].lstrip('#')
    back=tuple(bytes.fromhex(canvas))
    surface=tuple(bytes.fromhex(raw['tokens']['surface'].lstrip('#')))
    hue_counts=Counter()
    found=set()
    max_chroma=0
    for item in raw['colors']:
        channels=item['rgba']; alpha=channels[3] if len(channels)>3 else 1
        rgb=tuple(round(alpha*n+(1-alpha)*base) for n,base in zip(channels,back))
        hue,light,sat=colorsys.rgb_to_hls(*(n/255 for n in rgb))
        l,a,b=lab(rgb)
        chroma=(a*a+b*b)**.5
        max_chroma=max(max_chroma,chroma)
        if sat<.12 or abs(l-lab(back)[0])<3 or chroma<10:continue
        hue*=360
        bucket=('红' if hue<20 or hue>=335 else '琥珀' if hue<65 else '绿' if hue<155
                else '青' if hue<197 else '蓝' if hue<261 else '紫')
        hue_counts[bucket]+=item['count']
        found.add(rgb)
    delta=abs(lab(surface)[0]-lab(back)[0])
    return dict(tokens=raw['tokens'],distinct_styles=len(found),occurrences=sum(hue_counts.values()),hues=hue_counts,
                surface_canvas_delta_L=round(delta,2),max_chroma=round(max_chroma,2),
                passed=len(found)>=12 and len(hue_counts)>=4 and delta>=3 and max_chroma>=10)


def uniform_band(image,geom):
    """Longest near-solid run across the main column, counting unused space down to the viewport edge."""
    im=Image.open(BytesIO(image)).convert('RGB')
    x0,x1=geom['left']+4,geom['right']-4
    if x1<=x0:return {'height':0,'start':None}
    # For long pages also inspect everything below the initial fold (full-page screenshot).
    crop=im.crop((x0,0,x1,im.height))
    pixels=crop.load(); longest=start=0; first=None; previous=None
    for y in range(max(0,geom['top']),crop.height):
        rgb=pixels[1,y]
        # Exclude subpixel noise and narrow grid lines, detect even small text clusters.
        same=sum(max(abs(n-b) for n,b in zip(pixels[x,y],rgb))<=2 for x in range(1,crop.width,4))
        row_count=len(range(1,crop.width,4))
        if same>=row_count*.994:
            if first is None or previous is None or max(abs(n-b) for n,b in zip(rgb,previous))>2:first=y
            previous=rgb
            if y-first+1>longest:longest,start=y-first+1,first
        else:first=previous=None
    return {'height':longest,'start':start}


def size_report(s):
    table=s.pop('tableRows');aud=s.pop('auditRows')
    s.update(tableSample=len(table),tableMedian=median(table) if table else None,tableMin=min(table,default=None),
             auditSample=len(aud),auditMedian=median(aud) if aud else None,auditMin=min(aud,default=None))
    s['passed']=not s['under32'] and not s['fontIssues'] and (not table or median(table)>=40) and (not aud or min(aud)>=36)
    return s


async def measure(browser,cfg,key,dimensions,gate):
    async with gate:
        w,h=dimensions
        mode='review' if key in REVIEW else 'live'
        ctx=await browser.new_context(viewport={'width':w,'height':h},locale='zh-CN',timezone_id='Asia/Shanghai')
        page=await ctx.new_page();reads=PageReads(page);errors=[]
        page.on('pageerror', lambda e:errors.append(str(e)))
        row={'page':key,'mode':mode,'viewport':[w,h]}
        try:
            resp=await page.goto(f'{cfg.base}/?mode={mode}&page={key}',wait_until='domcontentloaded')
            await page.locator('.context-content').wait_for()
            await page.wait_for_timeout(cfg.settle_ms)
            initial=await page.evaluate("() => ({height:document.scrollingElement.scrollHeight, loading:[...document.querySelectorAll('.loading-skeleton,[aria-busy=true]')].some(e=>e.checkVisibility())})")
            settled=await reads.settle(18)
            await page.evaluate('document.fonts.ready')
            m=await page.evaluate(METRICS); geom=m['layout'];summary=key in SUMMARY
            if key in SCREENSHOTS and (w==1440 or key=='overview'):
                await page.screenshot(path=cfg.out/f'{key}-{mode}-{w}.png',animations='disabled')
            geom['uniform_band']=await asyncio.to_thread(uniform_band,await page.screenshot(full_page=True,animations='disabled'),geom) if summary else None
            geom['invisibleScrollbars']=[e for e in geom['scrollers'] if e['scrollbarWidth']=='none' or e['pseudo']=='none' or e['gutter']<=0]
            geom['errors']=errors;geom['initial_sample']=initial;geom['reads_settled']=settled
            geom['passed']=bool(resp and resp.ok and m['page']==key and m['mode']==mode and settled and not errors and
                geom['width']<=geom['clientWidth'] and not geom['clipping'] and not geom['invisibleScrollbars'] and
                (not summary or (geom['height']<=h*1.15 and geom['uniform_band']['height']<=120)))
            return ({**row,**geom},{**row,**size_report(m['size'])},{**row,**palette(m['color'])})
        except Exception as exc:
            return tuple({**row,'passed':False,'error':str(exc)} for _ in range(3))
        finally:await ctx.close()


def write(cfg,name,rows):
    report={'base':cfg.base,'passed':all(r['passed'] for r in rows),'rows':rows}
    (cfg.out/(name+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(f'{name}: {sum(r["passed"] for r in rows)}/{len(rows)}',flush=True)
    return report['passed']


async def run(cfg):
    cfg.out.mkdir(parents=True,exist_ok=True)
    cfg.base=cfg.base.rstrip('/')
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(ignore_default_args=['--hide-scrollbars'])
        try:
            passed=[]
            if cfg.only!='interactions':
                gate=asyncio.Semaphore(cfg.workers)
                rows=await asyncio.gather(*(measure(browser,cfg,k,size,gate) for size in SIZES for k in PAGES))
                for name,group in zip(('layout','sizes','colors'),zip(*rows)):
                    passed.append(write(cfg,name,group))
            if cfg.only!='metrics':
                from audit_controls import exercise
                passed.append(write(cfg,'interactions',await exercise(browser,cfg)))
        finally:await browser.close()
    return 0 if all(passed) else 1


if __name__=='__main__':
    args=argparse.ArgumentParser(description=__doc__)
    args.add_argument('--base',default='http://127.0.0.1:8899')
    args.add_argument('--out',type=Path,default=Path('/tmp/guanmai-ui-audit'))
    args.add_argument('--only',choices=('all','metrics','interactions'),default='all')
    args.add_argument('--settle-ms',type=int,default=2500)
    args.add_argument('--workers',type=int,default=2)
    raise SystemExit(asyncio.run(run(args.parse_args())))
