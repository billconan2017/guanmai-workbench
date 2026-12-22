import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {createRenderer,h,nextTick,ref} from 'vue'
import {compileScript,parse} from 'vue/compiler-sfc'
import axios from 'axios'

// Exercise the real SFC without a browser, network or production credentials.
const file=new URL('./FiveLevelPanel.vue',import.meta.url)
const {descriptor}=parse(readFileSync(file,'utf8'),{filename:file.pathname})
const {content}=compileScript(descriptor,{id:'fund-test',inlineTemplate:true})
const source=content.replace(/from ['"]([^'"]+)['"]/g,(_,key)=>{
  const url=key.endsWith('.vue')?'data:text/javascript,export default ()=>null':import.meta.resolve(key)
  return 'from '+JSON.stringify(url)
})
const Panel=(await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'))).default
const day='2026-12-22',at=hm=>Date.parse(day+'T'+hm+'+08:00')
const flush=async()=>{await new Promise(r=>setImmediate(r));await nextTick()}
const node=(tag,text='')=>({tag,text,children:[],props:{}})
const renderer=createRenderer({
  createElement:tag=>node(tag),createText:t=>node('text',t),createComment:()=>node('comment'),
  patchProp:(n,key,old,value)=>{n.props[key]=value},
  insert(n,parent,anchor){
    n.parent=parent
    parent.children.splice(anchor?parent.children.indexOf(anchor):parent.children.length,0,n)
  },
  remove(n){if(n.parent)n.parent.children.splice(n.parent.children.indexOf(n),1)},
  setElementText(n,text){n.text=text;n.children=[]},setText(n,text){n.text=text},
  parentNode:n=>n.parent,nextSibling:n=>n.parent.children[n.parent.children.indexOf(n)+1],
})
const flatten=n=>[n,...n.children.flatMap(flatten)]

function mount(t,reply){
  const root=node('root'),code=ref('603926'),date=ref(day),readOnly=ref(false)
  const clockTick=ref(at('09:35:43')),session=ref({today:day,state:'open'}),autoRefresh=ref(true)
  const calls=[]
  let show,tick
  globalThis.document={hidden:false,addEventListener(){},removeEventListener(){}}
  globalThis.IntersectionObserver=class {
    constructor(cb){show=flag=>cb([{isIntersecting:flag}])}
    observe(){} disconnect(){}
  }
  t.mock.method(globalThis,'setInterval',fn=>{tick=fn;return 1})
  t.mock.method(globalThis,'clearInterval',()=>{})
  t.mock.method(axios,'get',async (url,{params})=>{
    if(!url.endsWith('/fund-1min'))return {data:{code:code.value,status:'missing'}}
    calls.push(params)
    return {data:await reply(params,calls.length)}
  })
  const app=renderer.createApp({render:()=>h(Panel,{code:code.value,day:date.value,autoRefresh:autoRefresh.value})})
  app.provide('workbenchContext',{clockTick,session,readOnly})
  app.mount(root)
  t.after(()=>{app.unmount();delete globalThis.document;delete globalThis.IntersectionObserver})
  return {show,code,calls,date,readOnly,autoRefresh,session,
    text:()=>flatten(root).map(n=>n.text).join(''),
    refresh:()=>flatten(root).find(n=>n.tag==='button').props.onClick(),
    async advance(hm){clockTick.value=at(hm);await nextTick();tick();await flush()}}
}

test('minute funds render without depth and refresh from local receipts only', async t=>{
  const ui=mount(t,({codes},i)=>({series:{[codes]:[
    {t:day+' '+(i===1?'09:35':'09:36'),main:i*1e8},
    {t:day+' 15:00',main:99e8},
  ]}}))
  assert.equal(ui.calls.length,0)
  ui.show(true);await flush()
  assert.match(ui.text(),/源时间 09:35:00/)
  assert.match(ui.text(),/1.00 亿/)
  await ui.advance('09:36:20')
  assert.equal(ui.calls.length,1)
  await ui.advance('09:36:43')
  assert.equal(ui.calls.length,2)
  assert.ok(ui.calls.every(p=>p.local_only===true && p.codes==='603926' && p.day===day))
  assert.match(ui.text(),/源时间 09:36:00/)
  assert.match(ui.text(),/2.00 亿/)
  ui.show(false);await ui.advance('09:38:15')
  assert.match(ui.text(),/滞后/)
  assert.equal(ui.calls.length,2)
})

test('no automatic funds on break, holiday, hidden, paused, historical or review screens', async t=>{
  const ui=mount(t,()=>({status:'missing',series:{},stale:true}))
  ui.show(true);await flush()
  assert.equal(ui.calls.length,1)
  assert.match(ui.text(),/暂无当日分钟资金/)
  ui.refresh();await flush()
  assert.equal(ui.calls.at(-1).local_only,false)
  await ui.advance('11:30:12')
  document.hidden=true;await ui.advance('13:01:43')
  document.hidden=false;ui.autoRefresh.value=false;await ui.advance('13:02:43')
  ui.autoRefresh.value=true;ui.session.value.state='closed';await ui.advance('13:03:43')
  ui.session.value.state='open';ui.readOnly.value=true;await ui.advance('13:04:43')
  ui.date.value='2026-12-21';ui.readOnly.value=false;await ui.advance('13:05:43')
  assert.equal(ui.calls.length,2)
})

test('late funding cannot leak into the next stock or move a source clock backwards', async t=>{
  let finish
  const ui=mount(t,({codes},i)=>i===1?new Promise(r=>{finish=r}):{
    series:{[codes]:[{t:day+(i===2?' 09:35':' 09:32'),main:i*1e8}]},
  })
  ui.show(true)
  ui.code.value='600519';await flush()
  finish({series:{'603926':[{t:day+' 09:35',main:1e8}]}});await flush()
  assert.match(ui.text(),/2.00 亿/)
  await ui.advance('09:36:43')
  assert.match(ui.text(),/源时间 09:35:00 · 滞后/)
  assert.match(ui.text(),/2.00 亿/)
})

test('opening the card after close reads one local archive with no recurring upstream calls', async t=>{
  const ui=mount(t,({codes})=>({series:{[codes]:[{t:day+' 15:00',main:1e8}]}}))
  await ui.advance('15:12:43')
  ui.show(true);await flush()
  assert.match(ui.text(),/源时间 15:00:00/)
  await ui.advance('15:16:43')
  assert.equal(ui.calls.length,1)
  assert.equal(ui.calls[0].local_only,true)
})
