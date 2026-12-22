"""Exercise the rendered workbench. Writes are denied by the browser route before reaching FastAPI."""
import asyncio
from collections import Counter, deque
import hashlib
import re
from urllib.parse import urlsplit

from measure_layout import PAGES, REVIEW
from audit_transport import AuditTransport,PageReads

# Each recipe names real controls in the rendered page. Discover nested tab groups
# as new panes are mounted. Do not expand one recipe for every possible input value.
INVENTORY = """() => {
 const path=e=>{const bits=[];for(let n=e;n && n.tagName!=='BODY';n=n.parentElement){
    const siblings=[...(n.parentElement?.children||[])].filter(k=>k.tagName===n.tagName);
    bits.unshift(n.tagName.toLowerCase()+':nth-of-type('+(siblings.indexOf(n)+1)+')');
 }return 'body>'+bits.join('>')};
 const tabList='.wb-tabs,.wb-mode,.mp-tabs,.research-tabs,.period-tabs,.wb-phasebar,.exec-stage-tabs,[role=tablist]';
 const selectors='button,select,input,textarea,summary,[role=button],[role=tab],a[href],tbody tr';
 const root=document.querySelector('.wb-drawer') || document;
 return [...root.querySelectorAll(selectors)].filter(el=>el.getClientRects().length && el.checkVisibility({visibilityProperty:true}) &&
   !el.closest('.wb-sidebar') && (!el.matches('tbody tr') || Object.getOwnPropertySymbols(el).some(s=>String(s).includes('vei') && Object.keys(el[s]||{}).some(k=>k.startsWith('onClick')))))
 .map(el=>{
   const group=el.closest(tabList), inTab=el.tagName==='BUTTON' && group && group===el.parentElement;
   const caption=(el.getAttribute('aria-label')||el.innerText||el.placeholder||el.title||el.type||'').trim().replace(/\\s+/g,' ');

   const action=el.dataset.action||el.dataset.intent||'';
   return {path:path(el),name:caption.slice(0,120),tag:el.tagName,type:el.type||'',disabled:el.matches(':disabled,[aria-disabled=true]'),
     href:el.getAttribute('href'),action,active:el.matches('.active,.selected,.chosen,[aria-pressed=true],[aria-selected=true]'),
     help:!!el.closest('.help-tip'),tab:!!inTab,group:inTab?path(group):'',groupName:inTab?(group.getAttribute('aria-label')||[...group.classList].join(' ')):'',
     drawer:!!el.closest('.wb-drawer'), title:el.title,
     header:!!el.closest('.context-bar'), section:(el.closest('section,article')?.querySelector('h2,h3')?.innerText||'').slice(0,36),
     identifier:el.dataset.tab||'', page:document.querySelector('.context-workbench')?.dataset.page}
 })
}"""
STATE = """() => {
 const main=document.querySelector('.context-content'),drawer=document.querySelector('.wb-drawer');
 const el=drawer||main;
 const text=el?.innerText||'';
 const firstRows=[...el.querySelectorAll('tbody tr:first-child,.mp-summary-table .mp-rank-row:first-of-type,.exec-signal:first-of-type,.review-list>button:first-of-type')].filter(n=>n.checkVisibility()).map(n=>n.innerText.trim().slice(0,240));
 return {autoRefresh:document.querySelector('.context-refresh input')?.checked,firstRows,text,modal:!!document.querySelector('dialog[open]'),drawer:!!drawer,
   tooltip:document.querySelector('[role=tooltip]')?.textContent||'',
   uri:location.pathname+location.search,
   form:[...el.querySelectorAll('input,select,details,button[aria-expanded],th[aria-sort]')].filter(n=>n.getClientRects().length).map(n=>
    [n.tagName,n.type==='checkbox'?n.checked:n.value??n.open??n.getAttribute('aria-expanded')??n.getAttribute('aria-sort')]),
   charts:[...el.querySelectorAll('canvas')].filter(n=>n.width&&n.height).map(n=>{try {const c=document.createElement('canvas');c.width=60;c.height=28;
    c.getContext('2d').drawImage(n,0,0,60,28);return c.toDataURL()}catch{return ''}})}
}"""
WRITE=re.compile(r'补采|补库|补齐|同步.*数据|采集(?:本|盘|此|当|数)|采集$|刷新个股行情|立即执行|加入(?:观察|计划)|[＋+]\s*观察|保存|冻结.*(?:名单|计划)$|^(?:删除|清仓|重置)|刷新源数据')
NAV=re.compile(r'→\s*(标的工作台|模拟账户|盘中情绪|数据|复盘)|切到最近可用|切换至实时|^(?:实时模式|复盘模式)$')


def digest(value):
    return hashlib.md5(value.encode(),usedforsecurity=False).hexdigest()


def identity(control):
    return (control['path'], control['identifier'] or control['name'])


def skip_reason(c):
    if c['disabled']:return 'disabled'
    if (c['header'] and c['type']!='checkbox') or c['href'] or NAV.search(c['name']):return 'navigation'
    if c['action'] in {'write','primary','danger','collect','save'} or WRITE.search(c['name']):return 'write_or_reset'
    if c['tag']=='TEXTAREA':return 'editable_note'
    return None


async def audit_page(browser,cfg,key,gate,transport):
    async with gate:
        ctx=await browser.new_context(viewport={'width':1440,'height':900},locale='zh-CN',timezone_id='Asia/Shanghai',
                                      accept_downloads=True)
        await ctx.route('**/api/**',transport.handle)
        page=await ctx.new_page();pending=PageReads(page)
        page.set_default_timeout(1800)
        api=[]; errors=[]; downloads=[]
        def read(req):
            path=urlsplit(req.url).path
            if path.startswith('/api/') and (req.method=='GET' or
                    req.method=='POST' and path.endswith('/data-query') and req.post_data_json.get('refresh') is False):
                api.append(req.method+' '+path)
        page.on('request',read);page.on('download',lambda d:downloads.append(d.suggested_filename))
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.on('dialog',lambda dialog:dialog.dismiss())
        mode='review' if key in REVIEW else 'live'
        url=f'{cfg.base}/?mode={mode}&page={key}'
        # Both listings have optional current-day partitions. Use a proven partition for table controls.
        if key in ('capital','dragon'):
            resp=await ctx.request.get(cfg.base+'/assets/archive-index.json')
            if resp.ok:
                ds=(await resp.json())['panels']['lhb-daily' if key=='dragon' else 'capital-flow']
                if ds:url+='&day='+ds[0]
        skips=Counter(); checks=[];seen=set(); discovered=set(); expanded=set();recipes=deque([[]])
        def loc(c):return page.locator(c['path']).first
        async def reset(steps):
            await page.goto(url,wait_until='domcontentloaded')
            await page.locator('.context-content').wait_for()
            await page.wait_for_timeout(160)
            await pending.settle()
            for step in steps:
                target=loc(step)
                if not await target.count():raise RuntimeError('target was not rendered: '+step['name'])
                await target.click(timeout=2200)
                await page.wait_for_timeout(100)
                await pending.settle()
        async def probe(c,steps):
            el=loc(c)
            if not await el.count() or not await el.is_visible():await reset(steps)
            if not await el.count() or not await el.is_visible():return 'unavailable'
            if await el.is_disabled():return 'disabled'
            current=await el.evaluate("e=>(e.getAttribute('aria-label')||e.innerText||e.placeholder||e.title||e.type||'').trim().replace(/\\s+/g,' ').slice(0,120)")
            if current!=c['name']:return 'view_changed'
            if c['name']=='检查本地缺口':
                form=el.locator('xpath=ancestor::form[1]')
                await form.get_by_label('历史覆盖股票代码').fill('000555')
                await form.get_by_label('历史覆盖开始日期').fill('2026-12-07')
                await form.get_by_label('历史覆盖结束日期').fill('2026-12-08')
            if c['help']:await page.mouse.move(0,0)
            is_active=await el.evaluate("e=>e.matches('.active,.selected,.chosen,[aria-pressed=true],[aria-selected=true]')")
            before=await page.evaluate(STATE); start=len(api);d=len(downloads)
            change=None;is_select=c['tag']=='SELECT';is_input=c['tag']=='INPUT'
            if is_select:
                old=await el.input_value()
                values=await el.locator('option:not(:disabled)').evaluate_all('os=>os.map(o=>o.value)')
                alternative=next((v for v in values if v!=old),None)
                if alternative is None:return 'single_option'
                await el.select_option(alternative);change=old
            elif is_input:
                typ=c['type']
                if typ in ('text','search','number','date'):
                    old=await el.input_value()
                    val={'date':'2026-12-07','number':'1'}.get(typ,'000555')
                    if val==old:val={'date':'2026-12-08','number':'2'}.get(typ,'600198')
                    await el.fill(val);await el.press('Tab');change=old
                elif typ=='checkbox':await el.click()
                else:return 'unsupported_input'
            else:await el.click()
            await page.wait_for_timeout(50)
            if c['tab']:await pending.settle()
            after=await page.evaluate(STATE)
            active_now=await el.evaluate("e=>e.matches('.active,.selected,.chosen,[aria-pressed=true],[aria-selected=true]')") if c['tab'] and await el.count() else False
            if before==after and len(api)==start and len(downloads)==d:
                await page.wait_for_timeout(250)
                after=await page.evaluate(STATE)
            text_changed=digest(before['text'])!=digest(after['text'])
            signals=[s for s,success in [('text',text_changed),('drawer',before['drawer']!=after['drawer'] or before['modal']!=after['modal']),
                  ('tooltip',before['tooltip']!=after['tooltip']),('form',before['form']!=after['form'] or before['autoRefresh']!=after['autoRefresh']),
                  ('chart',before['charts']!=after['charts']),('request',len(api)>start),('url',before['uri']!=after['uri']),
                  ('download',len(downloads)>d)] if success]
            if c['tag']=='SUMMARY' and (c['path'],c['name']) not in expanded:
                if await el.locator('..').evaluate("d=>d.open && !!d.querySelector('button,select,input,details,a[href]')"):
                    expanded.add((c['path'],c['name']))
                    recipes.append(steps+[c])
            if after['drawer'] and not before['drawer'] and key=='review' and 'stock_drawer' not in expanded:
                expanded.add('stock_drawer')
                recipes.append(steps+[c])
            if c['help']:
                await page.mouse.move(0,0)
                tip=page.locator('[role=tooltip]:visible')
                if not await tip.count():signals=[]
                await page.locator('.context-heading h1').click()
                if await tip.count():signals=[]
            if before['uri']!=after['uri']:
                await reset(steps)
            elif after['modal'] and not before['modal']:
                await page.keyboard.press('Escape')
            elif before['drawer']!=after['drawer'] and after['drawer']:
                await page.locator('.wb-drawer .wb-close').click()
            elif change is not None and await el.count():
                if is_select:await el.select_option(change)
                else:await el.fill(change);await el.press('Tab')
            elif c['tag']=='SUMMARY' or (is_input and c['type']=='checkbox'):
                await el.click()
            record=dict(control=c['name'],kind=c['tag'],section=c['section'],view=[s['name'] for s in steps],
                before_md5=digest(before['text']),after_md5=digest(after['text']),requests=api[start:start+12],
                signals=signals,passed=bool(signals))
            if c['tab']:
                record.update(active=active_now,first_before=before['firstRows'],first_after=after['firstRows'])
                record['passed']=active_now and (is_active or text_changed or before['firstRows']!=after['firstRows'])
            if is_active and not signals and (not c['tab'] or active_now):
                record.update(passed=True,expected='already_selected')
            checks.append(record)
            return None

        try:
            while recipes:
                steps=recipes.popleft()
                await reset(steps)
                await pending.settle()
                controls=await page.evaluate(INVENTORY)
                groups={}
                for c in controls:
                    if c['tab']:
                        groups.setdefault(c['group'],[]).append(c)
                # Discover alternate panels before leaf controls change any local filters.
                for group,items in groups.items():
                    gid=(items[0]['groupName'],tuple(re.sub(r'\d+','N',c['name']) for c in items))
                    if gid in discovered:continue
                    discovered.add(gid)
                    options=[c for c in items if not skip_reason(c)]
                    active=next((c for c in options if c['active']),None)
                    for choice in sorted(options,key=lambda c:c['active']):
                        if choice['active'] and len(options)==1:
                            skips['single_selected_tab']+=1;continue
                        try:
                            reason=await probe(choice,steps)
                            if reason:skips[reason]+=1
                            if not choice['active']:recipes.append(steps+[choice])
                        except Exception as e:checks.append(dict(control=choice['name'],view=[s['name'] for s in steps],passed=False,error=str(e)[:230]))
                    if active and await loc(active).count():await loc(active).click()
                    await reset(steps)
                for c in controls:
                    if c['tab']:continue
                    if c['drawer'] and c['name']=='×':
                        # Closing this shared drawer is verified after every stock click.
                        continue
                    skip=skip_reason(c)
                    if skip:skips[skip]+=1;continue
                    ident=(c['section'],*identity(c))
                    if ident in seen:continue
                    seen.add(ident)
                    try:
                        reason=await probe(c,steps)
                        if reason:
                            if reason in ('view_changed','unavailable'):
                                await reset(steps)
                                reason=await probe(c,steps)
                            if reason in ('unavailable','view_changed','unsupported_input'):
                                checks.append(dict(control=c['name'],passed=False,error=reason))
                            elif reason:skips[reason]+=1
                    except Exception as e:
                        checks.append(dict(control=c['name'],view=[s['name'] for s in steps],passed=False,error=str(e)[:250]))
                        await reset(steps)
            bad=[r for r in checks if not r['passed']]
            print(f'{key}: {len(checks)} probes, failures: {[(r.get("control"),r.get("error","")[:70]) for r in bad]}',flush=True)
            return dict(page=key,passed=bool(checks) and not bad and not errors,checked=len(checks),dead=len(bad),
                        groups=len(discovered),skips=skips,errors=errors,failures=bad,checks=checks)
        except Exception as e:
            return dict(page=key,passed=False,error=str(e),checks=checks,skips=skips,errors=errors)
        finally:await ctx.close()


async def exercise(browser,cfg):
    gate=asyncio.Semaphore(cfg.workers)
    collector=await browser.new_context()
    transport=AuditTransport(collector.request)
    # Start the minute-by-minute system strip and deeper tab trees first.
    first=['system','replay','screen']
    order=first+[page for page in PAGES if page not in first]
    try:
        measured=await asyncio.gather(*(audit_page(browser,cfg,key,gate,transport) for key in order))
        by_page={row['page']:row for row in measured}
        results=[by_page[page] for page in PAGES]
    finally:await collector.close()
    for r in results:r['audit_transport']='Browser GET replay of identical URLs during control traversal'
    results.append({'page':'浏览器只读请求复用','passed':not transport.stats['read_errors'],'counts':dict(transport.stats)})
    from audit_regressions import regressions
    targeted=await regressions(browser,cfg.base)
    return [*results,{'page':'交互与只读专项',**targeted}]
