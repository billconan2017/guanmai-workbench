import test from 'node:test'
import assert from 'node:assert/strict'
import {createRenderer,h,nextTick,ref} from 'vue'
import axios from 'axios'
import {feedWarning,laggedQuote,useMarketFeed} from './useMarketFeed.js'

const day='2026-12-10'
const iso=hm=>day+'T'+hm+'+08:00'
const at=hm=>Date.parse(iso(hm))
const stale={phase:'stale',stale:true,source_at:iso('11:14:01'),as_of:iso('11:22:04'),
  error_code:'502',circuit:'cooldown',next_probe_at:iso('11:23:00')}

test('all live views use the last quote time and server age independently of receipt and card refreshes',()=>{
 const w=feedWarning(stale,at('11:22:04'),false)
 assert.equal(w.card,'11:14:01 · 滞后 8 分钟')
 assert.equal(w.label,'行情滞后 8 分钟（上游 502）')
 assert.match(feedWarning({...stale,error_code:'source_outside_session'},at('11:22:04'),false).label,/源报价时间不在交易时段/)
 assert.equal(w.wait,56)
 assert.equal(laggedQuote('11:12:59',at('11:22:04'),day),'11:12:59 · 滞后 9 分钟')
 assert.equal(laggedQuote('11:24:00',at('11:22:04'),day),'')
 for(const [input,now,review] of [[stale,at('11:22:04'),true],[{...stale,phase:'closed'},at('11:22:04'),false],
   [stale,at('11:30:00'),false],[{...stale,stale:false,phase:'live',source_at:iso('11:22:03')},at('11:22:04'),false]]){
   assert.equal(feedWarning(input,now,review),null)
 }
 assert.equal(feedWarning({...stale,source_at:null},at('11:22:04'),false).card,'最近截面待采')
 const offline=feedWarning({...stale,as_of:iso('11:14:01'),phase:'live',stale:false,error_code:null},at('11:22:04'),false)
 assert.equal(offline.label,'行情滞后 8 分钟')
})

test('one local poller per live shell; cooldown clicks, review and repeated pending clicks do not send a probe',async t=>{
 const originalDoc=globalThis.document
 globalThis.document={hidden:false,addEventListener(){},removeEventListener(){}}
 let reads=0,posts=0,finish,now=at('11:22:04')
 t.mock.method(Date,'now',()=>now)
 t.mock.method(axios,'get',async()=>{reads++;return {data:stale}})
 t.mock.method(axios,'post',()=>{posts++;return new Promise(done=>{finish=done})})
 const readOnly=ref(false),auto=ref(false),clock=ref(now),selected=ref(day)
 const renderer=createRenderer({createElement:()=>({}),insert(){},remove(){},setElementText(){},parentNode:()=>null,nextSibling:()=>null})
 let feed
 const app=renderer.createApp({setup(){feed=useMarketFeed(readOnly,auto,selected,clock);return ()=>h('div')}})
 app.mount({});t.after(()=>{app.unmount();if(originalDoc===undefined)delete globalThis.document;else globalThis.document=originalDoc})
 await new Promise(done=>setImmediate(done))
 assert.equal(reads,1);feed.retry();feed.retry();assert.equal(posts,0)
 assert.match(feed.feedback.value,/冷却至 11:23:00/)
 now=clock.value=at('11:23:01');feed.retry();feed.retry();assert.equal(posts,1)
 readOnly.value=true;await nextTick()
 finish({data:stale});await nextTick()
 assert.equal(feed.warning.value,null)
 assert.equal(feed.banner.value.stamp.clock,'11:14:01')
 feed.retry();assert.equal(posts,1)
})

test('opening outage labels the previous trading date wherever the retained quote appears',()=>{
 const yesterday='2026-12-09T15:35:00+08:00'
 const snapshot={...stale,as_of:iso('09:32:00'),source_day:'2026-12-09',source_at:yesterday}
 const warning=feedWarning(snapshot,at('09:32:00'),false)
 assert.equal(warning.sourceLabel,'2026-12-09 15:35:00')
 assert.match(warning.card,/^2026-12-09 15:35:00 · 滞后/)
 assert.equal(feedWarning(stale,at('11:22:04'),false).sourceLabel,'11:14:01')
 assert.match(laggedQuote(yesterday,at('09:32:00'),day),/^2026-12-09 15:35:00 · 滞后/)
})

test('a future quote gives an explicit warning without a fake age of zero',()=>{
 const state={...stale,phase:'live',stale:false,source_at:iso('11:23:05'),as_of:iso('11:22:04'),error_code:null}
 const warning=feedWarning(state,at('11:22:04'),false)
 assert.equal(warning.minutes,null)
 assert.match(warning.label,/源时间超前/)
})
