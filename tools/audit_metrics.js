// Measured in Chromium, including elements below the fold that can be scrolled to.
() => {
  const shell = document.querySelector('.context-workbench');
  const content = document.querySelector('.context-content');
  const css = getComputedStyle(shell);
  const rect = e => e.getBoundingClientRect();
  const visible = e => e.getClientRects().length && rect(e).height > 0 &&
    e.checkVisibility({visibilityProperty:true, opacityProperty:true});
  const label = e => (e.getAttribute('aria-label') || e.textContent || '').trim().replace(/\s+/g,' ').slice(0,45);
  const name = e => e.tagName.toLowerCase() + (e.classList.length ? '.'+Array.from(e.classList).slice(0,3).join('.') : '');
  const info = e => ({element:name(e), text:label(e), height:Math.round(rect(e).height*10)/10});
  const all = [shell,...shell.querySelectorAll('*')].filter(visible);
  const controls = all.filter(e => e.matches('button, a[href], [role=button], [role=tab], select, summary, input:not([type=hidden]), textarea') && !e.matches('option'));
  function clickableHeight(e) {
    const h=rect(e).height;
    if (!e.matches('input:is([type=checkbox],[type=radio])')) return h;
    return Math.max(h,...Array.from(e.labels||[],l=>rect(l).height));
  }
  const short = controls.filter(e=>clickableHeight(e)<31.99).map(info);
  const fontIssues=[], badges=[], fonts=[];
  const colors = new Map();
  const interactiveText = e => Array.from(e.childNodes).some(n=>n.nodeType===3 && n.nodeValue.trim());
  for (const e of all) {
    if (e.matches('svg, svg *, option, canvas, style, script')) continue;
    const s=getComputedStyle(e), text=interactiveText(e);
    if(text || e.matches('input:not([type=checkbox]):not([type=radio]),select')) {
      const size=parseFloat(s.fontSize);
      fonts.push(size);
      if(size < 12) {
        const badge=e.closest('.badge,[class*="badge"],.wb-eyebrow,.section-kicker,[class*="kicker"],sup,sub');
        (size>=11 && badge ? badges : fontIssues).push({...info(e),size});
      }
    }
    for(const [field,value] of [['fill',s.backgroundColor],['ink',text?s.color:null],
      ['border',s.borderTopStyle==='none'?null:s.borderTopColor]]) {
      if(!value)continue;
      const m=value.match(/^rgba?\(([^)]+)\)/);
      if(!m)continue;
      const rgb=m[1].match(/[\d.]+/g).map(Number);
      if(rgb.length===4 && rgb[3]<0.10)continue;
      if(!colors.has(value))colors.set(value,{rgba:rgb,count:0, uses:new Set()});
      colors.get(value).count++;colors.get(value).uses.add(field);
    }
  }
  const scrollers=all.filter(e=>e.closest('.context-content') && e.clientHeight && e.scrollHeight>e.clientHeight+2 &&
    /^(auto|scroll)$/.test(getComputedStyle(e).overflowY)).map(e=>({
    ...info(e),client:e.clientHeight,full:e.scrollHeight,overflow:getComputedStyle(e).overflowY,
    scrollbarWidth:getComputedStyle(e).scrollbarWidth, pseudo:getComputedStyle(e,'::-webkit-scrollbar').display,
    gutter:e.offsetWidth-e.clientWidth-parseFloat(getComputedStyle(e).borderLeftWidth)-parseFloat(getComputedStyle(e).borderRightWidth)
  }));
  // Text ellipses, collapsed details, chart/slider viewports and screen-reader text
  // have deliberate clipping. Page frames and panels should never clip their content.
  const structural = '.context-content,.page-frame,.page-scroll,.wb-main,.wb-panel,.market-panel,.account-space,.overview-dashboard';
  const clipping=all.filter(e=>e.matches(structural) && e.clientHeight && e.scrollHeight>e.clientHeight+3 &&
    /^(hidden|clip)$/.test(getComputedStyle(e).overflowY)).map(e=>({...info(e),visible:e.clientHeight,full:e.scrollHeight}));
  const candidates = Array.from(content.querySelectorAll('section,article,.page-fixed,details,.wb-panel,.mp-metrics,.mp-table-section,.mp-rankings,.summary-card,.monitor-card')).filter(visible);
  const top=[];
  for (const e of candidates.sort((a,b)=>rect(b).height-rect(a).height)) {
    if (top.length===3)break;
    if(e.matches('.market-panel,.overview-dashboard,.account-space') && candidates.some(c=>c!==e && e.contains(c)))continue;
    if(!top.some(x=>x.contains(e)||e.contains(x)))top.push(e);
  }
  const doc=document.scrollingElement, bounds=rect(content);
  const table=all.filter(e=>e.matches('table tbody tr')).map(e=>Math.round(rect(e).height*100)/100);
  const auditRows=all.filter(e=>e.matches('.monitor-row,.feed-row,.stage-row,.inspection-row,.run-row,.issue-row,.trade-row,.audit-row,.reason-list li,.timeline-item,.signal-entry'));
  return {page:shell.dataset.page,mode:shell.dataset.context,viewport:[innerWidth,innerHeight],
    layout:{height:doc.scrollHeight,width:doc.scrollWidth,clientWidth:doc.clientWidth,contentHeight:bounds.height,
      left:Math.ceil(Math.max(0,bounds.left)),right:Math.floor(Math.min(innerWidth,bounds.right)),top:Math.floor(bounds.top),
      top3:top.map(info),clipping,scrollers,footer:rect(document.querySelector('.wb-footer')).bottom},
    size:{targets:controls.length,under32:short,minTarget:Math.min(...controls.map(clickableHeight)),
      minFont:Math.min(...fonts),fontIssues,badges,tableRows:table,auditRows:auditRows.map(e=>rect(e).height)},
    color:{tokens:Object.fromEntries(['canvas','surface','surface-2','surface-3','line','accent','warn','up','down','info','teal','violet'].map(k=>[k,css.getPropertyValue('--'+k).trim()])),
      colors:Array.from(colors.values(),c=>({...c,uses:[...c.uses]}))}
  };
}
